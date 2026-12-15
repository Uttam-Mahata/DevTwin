"""Cloudflare Workers AI and Cloudflare AI Gateway LLM providers (uses httpx; zero extra dependencies)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Any

import httpx

from devtwin.llm.anthropic_api import _normalize_schema
from devtwin.llm.base import LLM
from devtwin.providers import rest

log = logging.getLogger(__name__)

DEFAULT_WORKERS_AI_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"
DEFAULT_GATEWAY_MODEL = f"workers-ai/{DEFAULT_WORKERS_AI_MODEL}"

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_FENCE_RE = re.compile(r"^```(?:json)?\s*\n?(.*?)\n?```$", re.DOTALL | re.IGNORECASE)
_SCHEMA_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def read_token(
    options: dict[str, Any],
    *,
    file_key: str,
    value_key: str,
    env_vars: tuple[str, ...] = (),
) -> str:
    """Resolve a secret from a file option, inline option, or environment variables."""
    file_path = options.get(file_key)
    if file_path:
        value = Path(str(file_path)).expanduser().read_text().strip()
        if not value or "\n" in value or "\r" in value:
            raise ValueError(f"Invalid credential file for {file_key}")
        return value
    inline = options.get(value_key)
    if inline:
        return str(inline).strip()
    for env_name in env_vars:
        env_val = os.environ.get(env_name, "").strip()
        if env_val:
            return env_val
    return ""


def build_aig_headers(
    options: dict[str, Any],
    *,
    gateway_token: str = "",
    task: str = "",
) -> dict[str, str]:
    """Build Cloudflare AI Gateway control headers (auth, caching, logging, retries, metadata)."""
    headers: dict[str, str] = {}
    if gateway_token:
        headers["cf-aig-authorization"] = f"Bearer {gateway_token}"
    if options.get("cache_ttl") is not None:
        headers["cf-aig-cache-ttl"] = str(int(options["cache_ttl"]))
    if options.get("skip_cache"):
        headers["cf-aig-skip-cache"] = "true"
    if options.get("max_attempts") is not None:
        headers["cf-aig-max-attempts"] = str(int(options["max_attempts"]))
    if options.get("collect_log") is not None:
        headers["cf-aig-collect-log"] = "true" if options["collect_log"] else "false"

    meta: dict[str, Any] = {}
    raw_meta = options.get("metadata")
    if isinstance(raw_meta, dict):
        meta.update(raw_meta)
    if task:
        meta["task"] = task
    if meta:
        headers["cf-aig-metadata"] = json.dumps(meta, separators=(",", ":"))
    return headers


async def post_json(
    url: str,
    *,
    headers: dict[str, str],
    payload: dict[str, Any],
    client: httpx.AsyncClient | None = None,
    retries: int = 3,
    base_delay: float = 0.5,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """POST JSON using the shared pooled httpx client (or an injected client) with bounded 429/5xx retries."""
    http_client = client if client is not None else rest.get_client()
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            response = await http_client.request(
                "POST",
                url,
                headers=headers,
                json=payload,
                timeout=timeout,
            )
            if response.status_code in _RETRYABLE_STATUS and attempt < retries:
                delay = rest._retry_delay(attempt, base_delay, response.headers.get("retry-after"))
                log.warning("POST %s returned %d; retrying in %.2fs", url, response.status_code, delay)
                await asyncio.sleep(delay)
                continue
            response.raise_for_status()
            return response.json()
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt >= retries:
                raise
            delay = rest._retry_delay(attempt, base_delay)
            log.warning("POST %s transport error (%s); retrying in %.2fs", url, type(exc).__name__, delay)
            await asyncio.sleep(delay)
    assert last_exc is not None  # pragma: no cover
    raise last_exc


def _parse_json_content(task: str, content: Any) -> dict[str, Any]:
    if isinstance(content, dict):
        return content
    if not isinstance(content, str):
        raise RuntimeError(f"{task}: unexpected response content type: {type(content).__name__}")
    text = content.strip()
    match = _FENCE_RE.match(text)
    if match:
        text = match.group(1).strip()
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{task}: invalid JSON from Cloudflare LLM: {exc}") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError(f"{task}: expected JSON object, got {type(parsed).__name__}")
    return parsed


class _CloudflareOpenAICompatLLM(LLM):
    """Shared OpenAI-compatible chat/completions structured output implementation for Cloudflare."""

    default_model: str = DEFAULT_WORKERS_AI_MODEL

    def __init__(self, settings: Any, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(settings, options)
        self._client = client
        self.model = str(options.get("model") or self.default_model)
        self.task_models: dict[str, str] = dict(options.get("models") or {})
        self.max_tokens = int(options.get("max_tokens", 2048))
        self.retries = int(options.get("retries", 3))
        self.base_delay = float(options.get("base_delay", 0.5))
        self.timeout = float(options.get("timeout", 60.0))

    def _endpoint_url(self) -> str:
        raise NotImplementedError

    def _request_headers(self, task: str) -> dict[str, str]:
        raise NotImplementedError

    async def structured(
        self,
        task: str,
        system: str,
        prompt: str,
        schema: dict[str, Any],
        *,
        token_file: str = "",
    ) -> dict[str, Any]:
        del token_file  # Cloudflare providers use their own API/gateway credentials, not Claude OAuth tokens.
        model = self.task_models.get(task, self.model)
        normalized = _normalize_schema(schema)
        schema_name = _SCHEMA_NAME_RE.sub("_", task).strip("_") or "response"
        url = self._endpoint_url()
        headers = self._request_headers(task)

        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "max_tokens": self.max_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": schema_name,
                    "strict": True,
                    "schema": normalized,
                },
            },
        }
        if "temperature" in self.options:
            payload["temperature"] = float(self.options["temperature"])

        try:
            data = await post_json(
                url,
                headers=headers,
                payload=payload,
                client=self._client,
                retries=self.retries,
                base_delay=self.base_delay,
                timeout=self.timeout,
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 400:
                raise
            log.info("Cloudflare model %s rejected json_schema (400); falling back to json_object", model)
            fallback_system = (
                f"{system}\n\n"
                "Respond with a single valid JSON object matching this JSON Schema:\n"
                f"{json.dumps(normalized)}"
            )
            fallback_payload = {
                **payload,
                "messages": [
                    {"role": "system", "content": fallback_system},
                    {"role": "user", "content": prompt},
                ],
                "response_format": {"type": "json_object"},
            }
            data = await post_json(
                url,
                headers=headers,
                payload=fallback_payload,
                client=self._client,
                retries=self.retries,
                base_delay=self.base_delay,
                timeout=self.timeout,
            )

        choices = data.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            raise RuntimeError(f"{task}: no choices in Cloudflare LLM response")
        message = choices[0].get("message") or {}
        return _parse_json_content(task, message.get("content"))


class CloudflareWorkersAILLM(_CloudflareOpenAICompatLLM):
    """Cloudflare Workers AI OpenAI-compatible chat completions provider (direct or via AI Gateway)."""

    default_model = DEFAULT_WORKERS_AI_MODEL

    def __init__(self, settings: Any, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(settings, options, client=client)
        self.account_id = str(options.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")).strip()
        if not self.account_id:
            raise ValueError("CloudflareWorkersAILLM requires options['account_id'] or CLOUDFLARE_ACCOUNT_ID")
        self.gateway_id = str(options.get("gateway_id") or "").strip()

    def _endpoint_url(self) -> str:
        if self.gateway_id:
            return (
                f"https://gateway.ai.cloudflare.com/v1/{self.account_id}/{self.gateway_id}"
                "/workers-ai/v1/chat/completions"
            )
        return f"https://api.cloudflare.com/client/v4/accounts/{self.account_id}/ai/v1/chat/completions"

    def _request_headers(self, task: str) -> dict[str, str]:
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
                "CloudflareWorkersAILLM requires api_token, api_token_file, CLOUDFLARE_API_TOKEN, or CLOUDFLARE_API_KEY"
            )

        if self.gateway_id:
            gw_token = read_token(
                self.options,
                file_key="gateway_token_file",
                value_key="gateway_token",
                env_vars=("CF_AIG_TOKEN", "CLOUDFLARE_AI_GATEWAY_TOKEN"),
            )
            headers.update(build_aig_headers(self.options, gateway_token=gw_token, task=task))
        return headers


class CloudflareAIGatewayLLM(_CloudflareOpenAICompatLLM):
    """Cloudflare AI Gateway unified OpenAI-compatible (/compat) chat completions provider."""

    default_model = DEFAULT_GATEWAY_MODEL

    def __init__(self, settings: Any, options: dict[str, Any], *, client: httpx.AsyncClient | None = None):
        super().__init__(settings, options, client=client)
        self.account_id = str(options.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")).strip()
        self.gateway_id = str(
            options.get("gateway_id") or os.environ.get("CLOUDFLARE_AI_GATEWAY_ID", "")
        ).strip()
        if not self.account_id:
            raise ValueError("CloudflareAIGatewayLLM requires options['account_id'] or CLOUDFLARE_ACCOUNT_ID")
        if not self.gateway_id:
            raise ValueError(
                "CloudflareAIGatewayLLM requires options['gateway_id'] or CLOUDFLARE_AI_GATEWAY_ID"
            )

    def _endpoint_url(self) -> str:
        return f"https://gateway.ai.cloudflare.com/v1/{self.account_id}/{self.gateway_id}/compat/chat/completions"

    def _request_headers(self, task: str) -> dict[str, str]:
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
        headers.update(build_aig_headers(self.options, gateway_token=gw_token, task=task))
        return headers
