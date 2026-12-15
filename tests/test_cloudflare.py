from __future__ import annotations

import json
import sys
import types

import httpx
import pytest

from devtwin.config import PluginRef, Settings
from devtwin.embeddings.cloudflare import (
    CloudflareAIGatewayEmbedder,
    CloudflareWorkersAIEmbedder,
)
from devtwin.llm.anthropic_api import AnthropicLLM
from devtwin.llm.cloudflare import (
    DEFAULT_GATEWAY_MODEL,
    DEFAULT_WORKERS_AI_MODEL,
    CloudflareAIGatewayLLM,
    CloudflareWorkersAILLM,
)
from devtwin.registry import ProviderFactory


def _settings() -> Settings:
    return Settings(_env_file=None)


def test_provider_factory_resolves_all_cloudflare_providers():
    llms = set(ProviderFactory.available("llms"))
    embedders = set(ProviderFactory.available("embedders"))
    assert {"cloudflare_workers_ai", "cloudflare_ai_gateway"}.issubset(llms)
    assert {"cloudflare_workers_ai", "cloudflare_ai_gateway"}.issubset(embedders)

    assert ProviderFactory.resolve("llms", "cloudflare_workers_ai") is CloudflareWorkersAILLM
    assert ProviderFactory.resolve("llms", "cloudflare_ai_gateway") is CloudflareAIGatewayLLM
    assert ProviderFactory.resolve("embedders", "cloudflare_workers_ai") is CloudflareWorkersAIEmbedder
    assert ProviderFactory.resolve("embedders", "cloudflare_ai_gateway") is CloudflareAIGatewayEmbedder

    llm = ProviderFactory.create_from_ref(
        "llms",
        PluginRef(provider="cloudflare_workers_ai", settings={"account_id": "acc-1", "api_token": "tok-1"}),
        _settings(),
    )
    assert isinstance(llm, CloudflareWorkersAILLM)
    assert llm.model == DEFAULT_WORKERS_AI_MODEL

    gw_llm = ProviderFactory.create_from_ref(
        "llms",
        PluginRef(provider="cloudflare_ai_gateway", settings={"account_id": "acc-1", "gateway_id": "gw-1"}),
        _settings(),
    )
    assert isinstance(gw_llm, CloudflareAIGatewayLLM)
    assert gw_llm.model == DEFAULT_GATEWAY_MODEL

    emb = ProviderFactory.create_from_ref(
        "embedders",
        PluginRef(provider="cloudflare_workers_ai", settings={"account_id": "acc-1", "api_token": "tok-1"}),
    )
    assert isinstance(emb, CloudflareWorkersAIEmbedder)
    assert emb.dims == 1024

    gw_emb = ProviderFactory.create_from_ref(
        "embedders",
        PluginRef(provider="cloudflare_ai_gateway", settings={"account_id": "acc-1", "gateway_id": "gw-1"}),
    )
    assert isinstance(gw_emb, CloudflareAIGatewayEmbedder)
    assert gw_emb.dims == 1024


async def test_workers_ai_llm_direct_url_schema_and_task_routing(tmp_path):
    token_file = tmp_path / "cf.token"
    token_file.write_text("cf-secret-token\n")
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps({"action": "reply", "score": 0.9})}}]},
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        llm = CloudflareWorkersAILLM(
            _settings(),
            {
                "account_id": "acc-123",
                "api_token_file": str(token_file),
                "models": {"triage": "@cf/meta/llama-3.1-8b-instruct-fast"},
            },
            client=client,
        )
        schema = {
            "type": "object",
            "properties": {
                "action": {"type": "string"},
                "nested": {"type": "object", "properties": {"k": {"type": "string"}}},
            },
            "required": ["action"],
        }
        out = await llm.structured("triage", "You triage.", "Fix login?", schema)
        assert out == {"action": "reply", "score": 0.9}
        assert len(seen) == 1
        req = seen[0]
        assert str(req.url) == "https://api.cloudflare.com/client/v4/accounts/acc-123/ai/v1/chat/completions"
        assert req.headers["authorization"] == "Bearer cf-secret-token"
        assert "cf-aig-authorization" not in req.headers

        body = json.loads(req.content)
        assert body["model"] == "@cf/meta/llama-3.1-8b-instruct-fast"
        assert body["response_format"]["type"] == "json_schema"
        assert body["response_format"]["json_schema"]["strict"] is True
        assert body["response_format"]["json_schema"]["name"] == "triage"
        norm = body["response_format"]["json_schema"]["schema"]
        assert norm["additionalProperties"] is False
        assert norm["properties"]["nested"]["additionalProperties"] is False
    finally:
        await client.aclose()


async def test_workers_ai_llm_gateway_url_and_400_json_object_fallback():
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append({"url": str(req.url), "headers": dict(req.headers), "body": body})
        if len(calls) == 1:
            return httpx.Response(400, json={"error": "json_schema not supported"}, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "```json\n{\"summary\": \"ok\"}\n```"}}]},
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        llm = CloudflareWorkersAILLM(
            _settings(),
            {
                "account_id": "acc-123",
                "gateway_id": "gw-prod",
                "api_token": "cf-api-tok",
                "gateway_token": "cf-gw-tok",
                "base_delay": 0.0,
            },
            client=client,
        )
        schema = {"type": "object", "properties": {"summary": {"type": "string"}}}
        out = await llm.structured("summarize", "Summarize thread.", "Hello world", schema)
        assert out == {"summary": "ok"}
        assert len(calls) == 2

        expected_url = (
            "https://gateway.ai.cloudflare.com/v1/acc-123/gw-prod/workers-ai/v1/chat/completions"
        )
        assert calls[0]["url"] == expected_url
        assert calls[0]["headers"]["authorization"] == "Bearer cf-api-tok"
        assert calls[0]["headers"]["cf-aig-authorization"] == "Bearer cf-gw-tok"
        assert calls[0]["body"]["response_format"]["type"] == "json_schema"

        assert calls[1]["url"] == expected_url
        assert calls[1]["body"]["response_format"] == {"type": "json_object"}
        assert "JSON Schema" in calls[1]["body"]["messages"][0]["content"]
        assert '"additionalProperties": false' in calls[1]["body"]["messages"][0]["content"]
    finally:
        await client.aclose()


async def test_workers_ai_llm_retries_on_429_and_503():
    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, request=req)
        if attempts == 2:
            return httpx.Response(503, request=req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok": true}'}}]},
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        llm = CloudflareWorkersAILLM(
            _settings(),
            {"account_id": "acc-1", "api_token": "tok-1", "retries": 3, "base_delay": 0.0},
            client=client,
        )
        res = await llm.structured("triage", "sys", "usr", {"type": "object"})
        assert res == {"ok": True}
        assert attempts == 3
    finally:
        await client.aclose()


async def test_ai_gateway_llm_compat_byok_and_headers():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"verdict": "approve"}'}}]},
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        # BYOK stored keys: no api_token => no Authorization header, only cf-aig-authorization
        llm = CloudflareAIGatewayLLM(
            _settings(),
            {
                "account_id": "acc-9",
                "gateway_id": "main-gw",
                "gateway_token": "gw-secret",
                "model": "anthropic/claude-sonnet-4-6",
                "models": {"triage": "openai/gpt-4o-mini"},
                "cache_ttl": 300,
                "skip_cache": True,
                "max_attempts": 2,
                "collect_log": True,
                "metadata": {"env": "prod"},
            },
            client=client,
        )
        out = await llm.structured("triage", "sys", "usr", {"type": "object"})
        assert out == {"verdict": "approve"}
        req = seen[0]
        assert str(req.url) == "https://gateway.ai.cloudflare.com/v1/acc-9/main-gw/compat/chat/completions"
        assert "authorization" not in req.headers
        assert req.headers["cf-aig-authorization"] == "Bearer gw-secret"
        assert req.headers["cf-aig-cache-ttl"] == "300"
        assert req.headers["cf-aig-skip-cache"] == "true"
        assert req.headers["cf-aig-max-attempts"] == "2"
        assert req.headers["cf-aig-collect-log"] == "true"
        assert json.loads(req.headers["cf-aig-metadata"]) == {"env": "prod", "task": "triage"}
        assert json.loads(req.content)["model"] == "openai/gpt-4o-mini"

        # Pass-through upstream key when api_token is supplied
        llm_pt = CloudflareAIGatewayLLM(
            _settings(),
            {
                "account_id": "acc-9",
                "gateway_id": "main-gw",
                "gateway_token": "gw-secret",
                "api_token": "upstream-key",
            },
            client=client,
        )
        await llm_pt.structured("summarize", "sys", "usr", {"type": "object"})
        assert seen[1].headers["authorization"] == "Bearer upstream-key"
        assert seen[1].headers["cf-aig-authorization"] == "Bearer gw-secret"
    finally:
        await client.aclose()


async def test_workers_ai_embedder_ordering_dims_and_urls():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 1, "embedding": [0.4, 0.5]},
                    {"index": 0, "embedding": [0.1, 0.2]},
                ]
            },
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        emb = CloudflareWorkersAIEmbedder(
            {"account_id": "acc-1", "api_token": "cf-tok", "model": "@cf/baai/bge-base-en-v1.5", "dims": 768},
            client=client,
        )
        assert emb.dims == 768
        assert await emb.embed([]) == []
        assert len(seen) == 0

        vecs = await emb.embed(["first", "second"])
        assert vecs == [[0.1, 0.2], [0.4, 0.5]]
        assert str(seen[0].url) == "https://api.cloudflare.com/client/v4/accounts/acc-1/ai/v1/embeddings"
        assert seen[0].headers["authorization"] == "Bearer cf-tok"
        assert json.loads(seen[0].content) == {
            "model": "@cf/baai/bge-base-en-v1.5",
            "input": ["first", "second"],
        }

        # With gateway_id configured on Workers AI embedder
        emb_gw = CloudflareWorkersAIEmbedder(
            {"account_id": "acc-1", "gateway_id": "gw-1", "api_token": "cf-tok", "gateway_token": "gw-tok"},
            client=client,
        )
        assert emb_gw.dims == 1024
        await emb_gw.embed(["hello"])
        assert str(seen[1].url) == "https://gateway.ai.cloudflare.com/v1/acc-1/gw-1/workers-ai/v1/embeddings"
        assert seen[1].headers["cf-aig-authorization"] == "Bearer gw-tok"
    finally:
        await client.aclose()


async def test_ai_gateway_embedder_compat_byok_and_headers():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(
            200,
            json={
                "data": [
                    {"index": 2, "embedding": [3.0]},
                    {"index": 0, "embedding": [1.0]},
                    {"index": 1, "embedding": [2.0]},
                ]
            },
            request=req,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        emb = CloudflareAIGatewayEmbedder(
            {
                "account_id": "acc-7",
                "gateway_id": "gw-7",
                "gateway_token": "aig-tok",
                "cache_ttl": 600,
                "metadata": {"svc": "memory"},
            },
            client=client,
        )
        assert emb.dims == 1024
        assert emb.model == "workers-ai/@cf/baai/bge-m3"
        vecs = await emb.embed(["a", "b", "c"])
        assert vecs == [[1.0], [2.0], [3.0]]
        req = seen[0]
        assert str(req.url) == "https://gateway.ai.cloudflare.com/v1/acc-7/gw-7/compat/embeddings"
        assert "authorization" not in req.headers
        assert req.headers["cf-aig-authorization"] == "Bearer aig-tok"
        assert req.headers["cf-aig-cache-ttl"] == "600"
        assert json.loads(req.headers["cf-aig-metadata"]) == {"svc": "memory"}
        assert json.loads(req.content) == {"model": "workers-ai/@cf/baai/bge-m3", "input": ["a", "b", "c"]}
    finally:
        await client.aclose()


def test_anthropic_llm_cloudflare_ai_gateway_config(monkeypatch):
    init_calls: list[dict] = []

    class FakeAsyncAnthropic:
        def __init__(self, **kwargs):
            init_calls.append(kwargs)

    fake_mod = types.SimpleNamespace(AsyncAnthropic=FakeAsyncAnthropic)
    monkeypatch.setitem(sys.modules, "anthropic", fake_mod)
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CF_AIG_TOKEN", raising=False)

    # 1. Default (no gateway config): preserves exact backwards compatibility
    AnthropicLLM(_settings(), {})
    assert init_calls[-1] == {}

    # 2. Nested cloudflare_gateway with stored BYOK key (no ANTHROPIC_API_KEY)
    AnthropicLLM(
        _settings(),
        {
            "cloudflare_gateway": {
                "account_id": "acc-anth",
                "gateway_id": "gw-anth",
                "gateway_token": "gw-tok-1",
                "cache_ttl": 120,
            }
        },
    )
    assert init_calls[-1] == {
        "base_url": "https://gateway.ai.cloudflare.com/v1/acc-anth/gw-anth/anthropic",
        "default_headers": {
            "cf-aig-authorization": "Bearer gw-tok-1",
            "cf-aig-cache-ttl": "120",
        },
        "api_key": "cf-aig-byok",
    }

    # 3. Flat account_id + gateway_id with ANTHROPIC_API_KEY pass-through
    monkeypatch.setenv("ANTHROPIC_API_KEY", "dummy-anthropic-key")
    AnthropicLLM(
        _settings(),
        {
            "account_id": "acc-flat",
            "gateway_id": "gw-flat",
            "gateway_token": "gw-tok-2",
        },
    )
    assert init_calls[-1] == {
        "base_url": "https://gateway.ai.cloudflare.com/v1/acc-flat/gw-flat/anthropic",
        "default_headers": {"cf-aig-authorization": "Bearer gw-tok-2"},
        "api_key": "dummy-anthropic-key",
    }


def test_cloudflare_missing_required_config_raises(monkeypatch):
    monkeypatch.delenv("CLOUDFLARE_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_AI_GATEWAY_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_TOKEN", raising=False)
    monkeypatch.delenv("CLOUDFLARE_API_KEY", raising=False)

    with pytest.raises(ValueError, match="account_id"):
        CloudflareWorkersAILLM(_settings(), {})
    with pytest.raises(ValueError, match="gateway_id"):
        CloudflareAIGatewayLLM(_settings(), {"account_id": "acc-1"})
    with pytest.raises(ValueError, match="account_id"):
        CloudflareWorkersAIEmbedder({})
    with pytest.raises(ValueError, match="gateway_id"):
        CloudflareAIGatewayEmbedder({"account_id": "acc-1"})
