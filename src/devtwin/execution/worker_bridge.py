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
from typing import TYPE_CHECKING, Any

from devtwin.audit import audit
from devtwin.execution.base import WorkerBackend

if TYPE_CHECKING:
    from devtwin.config import Settings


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
    builtin_sandbox: bool | None = None         # None = Claude Code default; False when gVisor isolates

    def to_json(self) -> dict[str, Any]:
        return {
            "mode": self.mode, "prompt": self.prompt, "system": self.system, "cwd": self.cwd,
            "resume": self.resume, "maxTurns": self.max_turns, "maxBudgetUsd": self.max_budget_usd,
            "timeoutMs": self.timeout_ms, "outputSchema": self.output_schema, "mcpServers": self.mcp_servers,
            "env": self.env, "model": self.model, "policy": {"denyPaths": self.deny_paths},
            "builtinSandbox": self.builtin_sandbox,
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


class _Collector:
    """Consumes the worker's NDJSON event stream (identical for every backend)."""

    def __init__(self, req: WorkerRequest, corr: dict[str, Any], on_session: Callable[[str], None] | None):
        self.req, self.corr, self.on_session = req, corr, on_session
        self.session_id: str | None = req.resume
        self.final: dict[str, Any] | None = None
        self.denials: list[dict[str, Any]] = []

    def feed(self, line: str | bytes) -> None:
        try:
            ev = json.loads(line)
        except (json.JSONDecodeError, TypeError):
            return
        if not isinstance(ev, dict):
            return
        t = ev.get("type")
        if t == "session":
            self.session_id = ev["session_id"]
            if self.on_session:
                self.on_session(self.session_id)
        elif t == "denied":
            self.denials.append(ev)
            audit("worker.pretooluse_denied", claude_session_id=self.session_id, tool=ev.get("tool"),
                  reason=ev.get("reason"), **self.corr)
        elif t == "tool":
            audit("worker.tool", claude_session_id=self.session_id, tool=ev.get("tool"), **self.corr)
        elif t == "gate":
            audit("sandbox.egress_gate", ok=ev.get("ok"), waited_ms=ev.get("waited_ms"), **self.corr)
        elif t == "result":
            self.final = ev

    def result(self, fallback_error: str = "", backend: str = "subprocess") -> WorkerResult:
        final = self.final or {"subtype": "error_no_result", "is_error": True, "result": fallback_error[-2000:]}
        res = WorkerResult(
            subtype=final.get("subtype", ""), is_error=bool(final.get("is_error")),
            session_id=final.get("session_id") or self.session_id, result=final.get("result", ""),
            structured_output=final.get("structured_output"),
            total_cost_usd=float(final.get("total_cost_usd") or 0),
            num_turns=int(final.get("num_turns") or 0), denials=self.denials,
        )
        audit("worker.result", claude_session_id=res.session_id, subtype=res.subtype, cost_usd=res.total_cost_usd,
              turns=res.num_turns, denials=len(self.denials), mode=self.req.mode, backend=backend, **self.corr)
        return res


def _corr(correlation: dict[str, Any] | None) -> dict[str, Any]:
    return {k: v for k, v in (correlation or {}).items() if k != "claude_session_id"}


def read_token(token_file: str) -> str:
    p = Path(token_file).expanduser() if token_file else None
    return p.read_text().strip() if p and p.exists() else ""


class WorkerBridge(WorkerBackend):
    """Subprocess backend: the worker runs inside the orchestrator container."""

    name = "subprocess"

    def __init__(self, worker_cmd: str, token_file: str = ""):
        self.cmd = shlex.split(worker_cmd)
        self.token_file = token_file

    @classmethod
    def from_settings(cls, settings: Settings, options: dict[str, Any] | None = None) -> WorkerBridge:
        opts = options or {}
        return cls(
            worker_cmd=opts.get("worker_cmd", settings.worker_cmd),
            token_file=opts.get("token_file", settings.claude_token_file),
        )

    def _env(self, token_file: str, extra: dict[str, str]) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("DEVTWIN_")}
        if tok := read_token(token_file or self.token_file):
            env["CLAUDE_CODE_OAUTH_TOKEN"] = tok
        env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] = "1"
        env.update(extra)
        return env

    async def run(self, req: WorkerRequest, *, token_file: str = "", correlation: dict[str, Any] | None = None,
                  on_session: Callable[[str], None] | None = None) -> WorkerResult:
        col = _Collector(req, _corr(correlation), on_session)
        proc = await asyncio.create_subprocess_exec(
            *self.cmd, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self._env(token_file, req.env),
            start_new_session=True, limit=16 * 1024 * 1024,
        )
        assert proc.stdin and proc.stdout and proc.stderr
        proc.stdin.write(json.dumps(req.to_json()).encode())
        await proc.stdin.drain()
        proc.stdin.close()
        stderr_task = asyncio.create_task(proc.stderr.read())

        async def pump() -> None:
            async for line in proc.stdout:  # type: ignore[union-attr]
                col.feed(line)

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
            col.final = {"subtype": "error_timeout", "is_error": True, "result": "worker wall-clock timeout"}
        err = (await stderr_task).decode(errors="replace")
        return col.result(err, self.name)
