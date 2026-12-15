"""Provider protocols. Implement one of these to plug a new surface into the devtwin.

* ``ChannelProvider`` — a conversational surface (Google Chat, Slack, Teams, AzDO comments...).
  Streams or receives inbound events and posts replies *as the devtwin owner*.
* ``CodeHostProvider`` — where branches/PRs/work items live (Azure DevOps, GitHub, GitLab...).
  Executes approved write actions and exposes read-only MCP servers to the Claude worker.

Each instance is bound to exactly one devtwin (credentials are per devtwin), which is what lets one
deployment host several people's devtwins without credential bleed.
"""

from __future__ import annotations

import asyncio
import os
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from devtwin.config import DevTwinProfile, RepoSpec, Settings
from devtwin.domain import InboundEvent, OutboundMessage, ProposedAction


@dataclass
class ProviderContext:
    settings: Settings
    devtwin: DevTwinProfile
    instance: str


class CommandError(RuntimeError):
    def __init__(self, cmd: list[str], code: int, stderr: str):
        super().__init__(f"{cmd[0]} exited {code}: {stderr.strip()[:500]}")
        self.code = code
        self.stderr = stderr


async def run_cmd(
    cmd: list[str],
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | Path | None = None,
    input: str | None = None,
    timeout: float = 60,
) -> str:
    full_env = {**os.environ, **(env or {})}
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=full_env,
        cwd=cwd,
    )
    try:
        out, err = await asyncio.wait_for(
            proc.communicate(input.encode() if input is not None else None), timeout
        )
    except TimeoutError:
        proc.kill()
        await proc.wait()
        raise CommandError(cmd, -1, "timeout") from None
    if proc.returncode != 0:
        raise CommandError(cmd, proc.returncode or -1, err.decode(errors="replace"))
    return out.decode(errors="replace")


class ChannelProvider(ABC):
    #: registry name, e.g. "gchat"
    name: str = ""

    def __init__(self, ctx: ProviderContext, settings: dict[str, Any]):
        self.ctx = ctx
        self.settings = settings
        self._ledger: Any = None

    def attach_ledger(self, ledger: Any) -> None:
        """Attach a durable ledger for optional polling cursor persistence."""
        self._ledger = ledger

    def _cursor_key(self, suffix: str) -> str:
        return f"{self.devtwin.id}:{self.ctx.instance}:{suffix}"

    async def _load_cursor(self, suffix: str) -> str | None:
        if self._ledger is not None and hasattr(self._ledger, "get_cursor"):
            return await self._ledger.get_cursor(self._cursor_key(suffix))
        return None

    async def _save_cursor(self, suffix: str, value: str) -> None:
        if self._ledger is not None and hasattr(self._ledger, "set_cursor"):
            await self._ledger.set_cursor(self._cursor_key(suffix), value)

    def verify_webhook(self, headers: Mapping[str, str], raw: bytes, fallback_secret: str = "") -> bool:
        """Verify an inbound webhook request. Fails closed by default; webhook channels must opt in."""
        return False

    @property
    def devtwin(self) -> DevTwinProfile:
        return self.ctx.devtwin

    async def events(self) -> AsyncIterator[InboundEvent]:
        """Long-running inbound stream. Webhook-only providers keep the default (no stream)."""
        if False:  # pragma: no cover
            yield  # type: ignore[misc]

    def parse_webhook(self, headers: Mapping[str, str], body: dict[str, Any]) -> list[InboundEvent]:
        """Translate a pushed webhook into events. Override for push-based providers."""
        return []

    @abstractmethod
    async def send(self, msg: OutboundMessage) -> dict[str, Any]:
        """Post ``msg`` as the devtwin owner. Returns a provider receipt (ids/urls)."""

    async def notify_owner(self, text: str) -> dict[str, Any]:
        """Send a private note to the owner (approval requests). Defaults to the self-DM target."""
        return await self.send(OutboundMessage(provider=self.name, target=self.devtwin.self_dm_target, text=text))

    async def health(self) -> bool:
        return True


class CodeHostProvider(ABC):
    name: str = ""

    def __init__(self, ctx: ProviderContext, settings: dict[str, Any]):
        self.ctx = ctx
        self.settings = settings
        self._ledger: Any = None

    def attach_ledger(self, ledger: Any) -> None:
        """Attach a durable ledger for optional polling cursor persistence."""
        self._ledger = ledger

    def _cursor_key(self, suffix: str) -> str:
        return f"{self.devtwin.id}:{self.ctx.instance}:{suffix}"

    async def _load_cursor(self, suffix: str) -> str | None:
        if self._ledger is not None and hasattr(self._ledger, "get_cursor"):
            return await self._ledger.get_cursor(self._cursor_key(suffix))
        return None

    async def _save_cursor(self, suffix: str, value: str) -> None:
        if self._ledger is not None and hasattr(self._ledger, "set_cursor"):
            await self._ledger.set_cursor(self._cursor_key(suffix), value)

    def verify_webhook(self, headers: Mapping[str, str], raw: bytes, fallback_secret: str = "") -> bool:
        """Verify an inbound webhook request. Fails closed by default; webhook channels must opt in."""
        return False

    @abstractmethod
    async def create_draft_pr(
        self, repo: RepoSpec, worktree: Path, branch: str, title: str, body: str,
        work_items: list[str] | None = None,
    ) -> dict[str, Any]:
        """Push ``branch`` from ``worktree`` and open a *draft* PR. Returns ``{"url": ...}``."""

    @abstractmethod
    async def apply_action(self, action: ProposedAction) -> dict[str, Any]:
        """Execute any other approved write action this host understands (work-item updates...)."""

    def mcp_servers(self) -> dict[str, Any]:
        """Read-only MCP servers handed to the Claude worker (Agent SDK ``mcpServers`` shape)."""
        return {}


    async def health(self) -> bool:
        return True
