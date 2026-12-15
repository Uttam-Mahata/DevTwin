"""Direct Anthropic Messages API provider (needs ANTHROPIC_API_KEY; ``pip install devtwin[anthropic]``)."""

from __future__ import annotations

import json
import os
from typing import Any

from devtwin.llm.base import LLM

DEFAULT_MODEL = "claude-sonnet-4-6"
DEFAULT_TASK_MODELS: dict[str, str] = {
    "triage": "claude-haiku-4-5",
    "summarize": "claude-haiku-4-5",
}


def _normalize_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of a JSON Schema with ``additionalProperties: False`` on every object node."""
    out: dict[str, Any] = dict(schema)
    if isinstance(out.get("properties"), dict):
        out["properties"] = {
            k: _normalize_schema(v) if isinstance(v, dict) else v
            for k, v in out["properties"].items()
        }
    if isinstance(out.get("items"), dict):
        out["items"] = _normalize_schema(out["items"])
    elif isinstance(out.get("items"), list):
        out["items"] = [_normalize_schema(i) if isinstance(i, dict) else i for i in out["items"]]
    for combinator in ("anyOf", "oneOf", "allOf"):
        if isinstance(out.get(combinator), list):
            out[combinator] = [_normalize_schema(s) if isinstance(s, dict) else s for s in out[combinator]]
    for defs_key in ("$defs", "definitions"):
        if isinstance(out.get(defs_key), dict):
            out[defs_key] = {
                k: _normalize_schema(v) if isinstance(v, dict) else v
                for k, v in out[defs_key].items()
            }
    if out.get("type") == "object" or "properties" in out:
        out["additionalProperties"] = False
    return out


def _cloudflare_gateway_kwargs(options: dict[str, Any]) -> dict[str, Any]:
    """Return AsyncAnthropic kwargs for Cloudflare AI Gateway routing, or {} if not configured."""
    gw = options.get("cloudflare_gateway")
    if isinstance(gw, dict):
        cfg = gw
    elif options.get("account_id") and options.get("gateway_id"):
        cfg = options
    else:
        return {}

    account_id = str(cfg.get("account_id") or os.environ.get("CLOUDFLARE_ACCOUNT_ID", "")).strip()
    gateway_id = str(cfg.get("gateway_id") or os.environ.get("CLOUDFLARE_AI_GATEWAY_ID", "")).strip()
    if not account_id or not gateway_id:
        raise ValueError("Cloudflare AI Gateway routing requires both account_id and gateway_id")

    from devtwin.llm.cloudflare import build_aig_headers, read_token

    gw_token = read_token(
        cfg,
        file_key="gateway_token_file",
        value_key="gateway_token",
        env_vars=("CF_AIG_TOKEN", "CLOUDFLARE_AI_GATEWAY_TOKEN"),
    )
    headers = build_aig_headers(cfg, gateway_token=gw_token)
    kwargs: dict[str, Any] = {
        "base_url": f"https://gateway.ai.cloudflare.com/v1/{account_id}/{gateway_id}/anthropic",
    }
    if headers:
        kwargs["default_headers"] = headers

    api_key = read_token(
        cfg,
        file_key="api_key_file",
        value_key="api_key",
        env_vars=(),
    ) or read_token(
        options,
        file_key="api_key_file",
        value_key="api_key",
        env_vars=("ANTHROPIC_API_KEY",),
    )
    if api_key:
        kwargs["api_key"] = api_key
    elif gw_token:
        # Stored BYOK key in Cloudflare AI Gateway dashboard; AsyncAnthropic requires a non-empty api_key.
        kwargs["api_key"] = "cf-aig-byok"
    return kwargs


class AnthropicLLM(LLM):
    def __init__(self, settings, options, *, client: Any = None):
        super().__init__(settings, options)
        if client is not None:
            self.client = client
        else:
            import anthropic  # optional dependency

            gw_kwargs = _cloudflare_gateway_kwargs(options)
            self.client = anthropic.AsyncAnthropic(**gw_kwargs) if gw_kwargs else anthropic.AsyncAnthropic()
        self.model = options.get("model", DEFAULT_MODEL)
        default_tasks = {} if "model" in options else DEFAULT_TASK_MODELS
        self.task_models: dict[str, str] = {**default_tasks, **(options.get("models") or {})}

    async def structured(self, task, system, prompt, schema, *, token_file=""):
        model = self.task_models.get(task, self.model)
        max_tokens = int(self.options.get("max_tokens", 2048))
        system_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]
        normalized = _normalize_schema(schema)

        try:
            msg = await self.client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_blocks,
                messages=[{"role": "user", "content": prompt}],
                output_config={"format": {"type": "json_schema", "schema": normalized}},
            )
        except TypeError as exc:
            if "output_config" not in str(exc):
                raise
            # Graceful fallback for older anthropic SDK versions without native output_config.
            msg = await self.client.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system_blocks,
                messages=[{"role": "user", "content": prompt}],
                tools=[{"name": "respond", "description": "Return the answer", "input_schema": schema}],
                tool_choice={"type": "tool", "name": "respond"},
            )
            for block in msg.content:
                if getattr(block, "type", None) == "tool_use":
                    return dict(block.input)
            raise RuntimeError(f"{task}: no structured output: {json.dumps([b.type for b in msg.content])}") from exc

        for block in msg.content:
            if getattr(block, "type", None) == "text":
                data = json.loads(block.text)
                if isinstance(data, dict):
                    return data
            if getattr(block, "type", None) == "tool_use":
                return dict(block.input)
        raise RuntimeError(f"{task}: no structured output: {json.dumps([b.type for b in msg.content])}")
