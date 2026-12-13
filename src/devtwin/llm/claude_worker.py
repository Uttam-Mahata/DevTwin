"""LLM calls routed through the Node worker in tool-less ``complete`` mode.

This lets the whole system run on a single Claude Code OAuth token (CLAUDE_CODE_OAUTH_TOKEN), which
the raw Messages API does not accept.
"""

from __future__ import annotations

from devtwin.execution.worker_bridge import WorkerBridge, WorkerRequest
from devtwin.llm.base import LLM


class LLMError(RuntimeError):
    pass


class ClaudeWorkerLLM(LLM):
    def __init__(self, settings, options):
        super().__init__(settings, options)
        self.bridge = WorkerBridge(settings.worker_cmd, settings.claude_token_file)

    async def structured(self, task, system, prompt, schema, *, token_file=""):
        models: dict[str, str] = self.options.get("models", {})
        res = await self.bridge.run(
            WorkerRequest(
                mode="complete", prompt=prompt, system=system, output_schema=schema,
                max_turns=int(self.options.get("max_turns", 3)),
                max_budget_usd=float(self.options.get("max_budget_usd", 0.25)),
                timeout_ms=int(self.options.get("timeout_ms", 120_000)),
                model=models.get(task) or self.options.get("model"),
            ),
            token_file=token_file, correlation={"llm_task": task},
        )
        if res.is_error or not isinstance(res.structured_output, dict):
            raise LLMError(f"{task}: {res.subtype}: {res.result[:300]}")
        return res.structured_output
