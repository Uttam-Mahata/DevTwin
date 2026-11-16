"""Direct Anthropic Messages API provider (needs ANTHROPIC_API_KEY; ``pip install digital-twin[anthropic]``)."""

from __future__ import annotations

import json

from twin.llm.base import LLM


class AnthropicLLM(LLM):
    def __init__(self, settings, options):
        super().__init__(settings, options)
        import anthropic  # optional dependency

        self.client = anthropic.AsyncAnthropic()
        self.model = options.get("model", "claude-sonnet-5-5")

    async def structured(self, task, system, prompt, schema, *, token_file=""):
        msg = await self.client.messages.create(
            model=self.options.get("models", {}).get(task, self.model),
            max_tokens=int(self.options.get("max_tokens", 2048)),
            system=system,
            messages=[{"role": "user", "content": prompt}],
            tools=[{"name": "respond", "description": "Return the answer", "input_schema": schema}],
            tool_choice={"type": "tool", "name": "respond"},
        )
        for block in msg.content:
            if block.type == "tool_use":
                return dict(block.input)
        raise RuntimeError(f"{task}: no structured output: {json.dumps([b.type for b in msg.content])}")
