"""Direct Anthropic Messages API provider (needs ANTHROPIC_API_KEY; ``pip install devtwin[anthropic]``)."""

from __future__ import annotations

import json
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


class AnthropicLLM(LLM):
    def __init__(self, settings, options, *, client: Any = None):
        super().__init__(settings, options)
        if client is not None:
            self.client = client
        else:
            import anthropic  # optional dependency

            self.client = anthropic.AsyncAnthropic()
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
