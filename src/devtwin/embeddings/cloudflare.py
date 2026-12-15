"""Cloudflare Workers AI and Cloudflare AI Gateway embedding providers (uses httpx; zero extra dependencies)."""

from __future__ import annotations

import os
from typing import Any

import httpx

from devtwin.embeddings.base import Embedder
from devtwin.llm.cloudflare import build_aig_headers, post_json, read_token

DEFAULT_WORKERS_AI_EMBED_MODEL = "@cf/baai/bge-m3"
DEFAULT_GATEWAY_EMBED_MODEL = f"workers-ai/{DEFAULT_WORKERS_AI_EMBED_MODEL}"


class _CloudflareOpenAICompatEmbedder(Embedder):
    """Shared OpenAI-compatible /embeddings implementation for Cloudflare."""

    dims: int = 1024
    default_model: str = DEFAULT_WORKERS_AI_EMBED_MODEL

    def __init__(self, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(options)
        self._client = client
        self.model = str(options.get("model") or self.default_model)
        self.retries = int(options.get("retries", 3))
        self.base_delay = float(options.get("base_delay", 0.5))
        self.timeout = float(options.get("timeout", 60.0))

    def _endpoint_url(self) -> str:
        raise NotImplementedError

    def _request_headers(self) -> dict[str, str]:
        raise NotImplementedError

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        data = await post_json(
            self._endpoint_url(),
            headers=self._request_headers(),
            payload={"model": self.model, "input": texts},
            client=self._client,
            retries=self.retries,
            base_delay=self.base_delay,
            timeout=self.timeout,
        )
        items = data.get("data")
        if not isinstance(items, list):
            raise RuntimeError("Cloudflare embeddings response missing 'data' list")
        ordered = sorted(enumerate(items), key=lambda pair: pair[1].get("index", pair[0]))
        return [list(item["embedding"]) for _, item in ordered]


class CloudflareWorkersAIEmbedder(_CloudflareOpenAICompatEmbedder):
    """Cloudflare Workers AI embeddings provider (default: @cf/baai/bge-m3, 1024d)."""

    dims: int = 1024
    default_model = DEFAULT_WORKERS_AI_EMBED_MODEL

    def __init__(self, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(options, client=client)
        self.account_id = str(options.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")).strip()
        if not self.account_id:
            raise ValueError(
                "CloudflareWorkersAIEmbedder requires options['account_id'] or CLOUDFLARE_ACCOUNT_ID"
            )
        self.gateway_id = str(options.get("gateway_id") or "").strip()

    def _endpoint_url(self) -> str:
        if self.gateway_id:
            return (
                f"https://gateway.ai.cloudflare.com/v1/{self.account_id}/{self.gateway_id}"
                "/workers-ai/v1/embeddings"
            )
        return f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/v1/embeddings"

    def _request_headers(self) -> dict[str, str]:
        api_token = read_token(
            self.options,
            file_key="api_token_file",
            value_key="api_token",
            env_vars=("CLOUDFLARE_API_TOKEN", "CLOUDFLARE_API_KEY"),
        )
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        elif not self.gateway_id:
            raise ValueError(
                "CloudflareWorkersAIEmbedder requires api_token, api_token_file, "
                "CLOUDFLARE_API_TOKEN, or CLOUDFLARE_API_KEY"
            )
        if self.gateway_id:
            gw_token = read_token(
                self.options,
                file_key="gateway_token_file",
                value_key="gateway_token",
                env_vars=("CF_AIG_TOKEN", "CLOUDFLARE_AI_GATEWAY_TOKEN"),
            )
            headers.update(build_aig_headers(self.options, gateway_token=gw_token))
        return headers


class CloudflareAIGatewayEmbedder(_CloudflareOpenAICompatEmbedder):
    """Cloudflare AI Gateway unified (/compat) embeddings provider (default: workers-ai/@cf/baai/bge-m3, 1024d)."""

    dims: int = 1024
    default_model = DEFAULT_GATEWAY_EMBED_MODEL

    def __init__(self, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(options, client=client)
        self.account_id = str(options.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")).strip()
        self.gateway_id = str(
            options.get("gateway_id") or os.environ.get("CLOUDFLARE_AI_GATEWAY_ID", "")
        ).strip()
        if not self.account_id:
            raise ValueError(
                "CloudflareAIGatewayEmbedder requires options['account_id'] or CLOUDFLARE_ACCOUNT_ID"
            )
        if not self.gateway_id:
            raise ValueError(
                "CloudflareAIGatewayEmbedder requires options['gateway_id'] or CLOUDFLARE_AI_GATEWAY_ID"
            )

    def _endpoint_url(self) -> str:
        return f"https://gateway.ai.cloudflare.com/v1/{self.account_id}/{self.gateway_id}/compat/embeddings"

    def _request_headers(self) -> dict[str, str]:
        gw_token = read_token(
            self.options,
            file_key="gateway_token_file",
            value_key="gateway_token",
            env_vars=("CF_AIG_TOKEN", "CLOUDFLARE_AI_GATEWAY_TOKEN"),
        )
        upstream_token = read_token(
            self.options,
            file_key="api_token_file",
            value_key="api_token",
            env_vars=(),
        ) or read_token(
            self.options,
            file_key="api_key_file",
            value_key="api_key",
            env_vars=(),
        )
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if upstream_token:
            headers["Authorization"] = f"Bearer {upstream_token}"
        headers.update(build_aig_headers(self.options, gateway_token=gw_token))
        return headers
