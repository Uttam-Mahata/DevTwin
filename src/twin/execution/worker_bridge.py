"""Bridge to the Node Claude Agent SDK worker (subprocess, JSON in / NDJSON out)."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from twin.audit import audit


@dataclass
class WorkerRequest:
    mode: str                                   # "engineer" | "complete"
    prompt: str
    system: str = ""
    cwd: str | None = None
    resume: str | None = None
    max_turns: int = 25
    max_budget_usd: float = 2.0
    timeout_ms: int = 300_000
    output_schema: dict[str, Any] | None = None
    mcp_servers: dict[str, Any] = field(default_factory=dict)
    env: dict[str, str] = field(default_factory=dict)
    model: str | None = None
    deny_paths: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "prompt": self.prompt, "system": self.system, "cwd": self.cwd,
            "resume": self.resume, "maxTurns": self.max_turns, "maxBudgetUsd": self.max_budget_usd,
            "timeoutMs": self.timeout_ms, "outputSchema": self.output_schema, "mcpServers": self.mcp_servers,
            "env": self.env, "model": self.model, "policy": {"denyPaths": self.deny_paths},
        }


@dataclass
class WorkerResult:
    subtype: str
    is_error: bool
    session_id: str | None
    result: str
    structured_output: Any
    total_cost_usd: float
    num_turns: int
    denials: list[dict[str, Any]]


class WorkerBridge:
    def __init__(self, worker_cmd: str, token_file: str = ""):
        self.cmd = shlex.split(worker_cmd)
        self.token_file = token_file

    def _env(self, token_file: str, extra: dict[str, str]) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TWIN_")}
        tf = token_file or self.token_file
        if tf and Path(tf).expanduser().exists():
            env["CLAUDE_CODE_OAUTH_TOKEN"] = Path(tf).expanduser().read_text().strip()
        env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        env.update(extra)
        return env

    async def run(self, req: WorkerRequest, *, token_file: str = "", correlation: dict[str, Any] | None = None,
                  on_session: Callable[[str], None] | None = None) -> WorkerResult:
        corr = {k: v for k, v in (correlation or {}).items() if k != "claude_session_id"}
        proc = await asyncio.create_subprocess_exec(
            *self.cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._env(token_file, req.env),
            start_new_session=True, limit=16 * 1024 * 1024,
        )
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(json.dumps(req.to_json()).encode())
        await proc.stdin.drain()
        proc.stdin.close()

        session_id, final, denials = req.resume, None, []
        stderr_task = asyncio.create_task(proc.stderr.read())

        async def pump() -> None:
            nonlocal session_id, final
            async for line in proc.stdout:  # type: ignore[union-attr]
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                t = ev.get("type")
                if t == "session":
                    session_id = ev["session_id"]
                    if on_session:
                        on_session(session_id)
                elif t == "denied":
                    denials.append(ev)
                    audit("worker.pretooluse_denied", claude_session_id=session_id, tool=ev.get("tool"),
                          reason=ev.get("reason"), **corr)
                elif t == "tool":
                    audit("worker.tool", claude_session_id=session_id, tool=ev.get("tool"), **corr)
                elif t == "result":
                    final = ev

        # Hard wall clock slightly beyond the worker's own abort so a hung SDK cannot outlive budget.
        try:
            await asyncio.wait_for(pump(), timeout=req.timeout_ms / 1000 + 30)
            await proc.wait()
        except TimeoutError:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
            final = {"subtype": "error_timeout", "is_error": True, "result": "worker wall-clock timeout"}
        err = (await stderr_task).decode(errors="replace")
        if final is None:
            final = {"subtype": "error_no_result", "is_error": True, "result": err[-2000:]}
        res = WorkerResult(
            subtype=final.get("subtype", ""), is_error=bool(final.get("is_error")),
            session_id=final.get("session_id") or session_id, result=final.get("result", ""),
            structured_output=final.get("structured_output"), total_cost_usd=float(final.get("total_cost_usd") or 0),
            num_turns=int(final.get("num_turns") or 0), denials=denials,
        )
        audit("worker.result", claude_session_id=res.session_id, subtype=res.subtype, cost_usd=res.total_cost_usd,
              turns=res.num_turns, denials=len(denials), mode=req.mode, **corr)
        return res
