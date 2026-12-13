"""Local provider: an in-process channel + code host for dev, CI and e2e tests.

Inbound events are pushed with ``LocalChannel.inject`` (or the ``POST /local/{devtwin}/inject`` HTTP
endpoint); outbound messages are appended to ``settings.outbox`` (JSONL) and kept in memory.
The local code host pushes to a plain git remote (e.g. a bare repo on disk) and "opens" a PR by
recording it in the outbox, which is enough to exercise the full governance path.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from devtwin.config import RepoSpec
from devtwin.domain import ConversationKind, InboundEvent, OutboundMessage, ProposedAction, thread_key
from devtwin.execution.conflicts import check_proposal, publication_lock
from devtwin.providers.base import ChannelProvider, CodeHostProvider, run_cmd


class LocalChannel(ChannelProvider):
    name = "local"

    def __init__(self, ctx, settings):
        super().__init__(ctx, settings)
        self._q: asyncio.Queue[InboundEvent] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []

    def make_event(self, text: str, *, sender: str, target: str = "local/space", thread: str = "t1",
                   conversation: str = "group", mentions_owner: bool = True,
                   event_id: str | None = None) -> InboundEvent:
        conv = ConversationKind(conversation)
        if target == self.devtwin.self_dm_target:
            conv = ConversationKind.SELF
        return InboundEvent(
            event_id=event_id or uuid.uuid4().hex, devtwin_id=self.devtwin.id, provider=self.ctx.instance,
            thread_id=thread_key(self.devtwin.id, "local", target.replace("/", "-"), thread),
            conversation=conv, target=target, reply_ref=thread, sender_id=sender, text=text,
            mentions_owner=mentions_owner,
        )

    async def inject(self, event: InboundEvent) -> None:
        await self._q.put(event)

    async def events(self) -> AsyncIterator[InboundEvent]:
        while True:
            yield await self._q.get()

    def _record(self, rec: dict[str, Any]) -> None:
        self.sent.append(rec)
        if out := self.settings.get("outbox"):
            Path(out).parent.mkdir(parents=True, exist_ok=True)
            with open(out, "a") as fh:
                fh.write(json.dumps(rec) + "\n")

    async def send(self, msg: OutboundMessage) -> dict[str, Any]:
        rec = {"kind": "message", **msg.model_dump()}
        self._record(rec)
        return {"name": f"local-{len(self.sent)}"}


class LocalCodeHost(CodeHostProvider):
    name = "local"

    async def create_draft_pr(self, repo: RepoSpec, worktree: Path, branch: str, title: str,
                              body: str, work_items: list[str] | None = None) -> dict[str, Any]:
        target = repo.base_ref.removeprefix("origin/").removeprefix("refs/heads/")
        async with publication_lock(repo.url, target):
            head = await check_proposal(worktree, repo.url, target, [])
            await run_cmd(["git", "push", repo.url, f"{head}:refs/heads/{branch}"], cwd=worktree, timeout=60)
        rec = {"kind": "draft_pr", "repo": repo.name, "branch": branch, "title": title, "body": body}
        if out := self.settings.get("outbox"):
            with open(out, "a") as fh:
                fh.write(json.dumps(rec) + "\n")
        return {"url": f"local://{repo.name}/pr/{branch}"}

    async def apply_action(self, action: ProposedAction) -> dict[str, Any]:
        if out := self.settings.get("outbox"):
            with open(out, "a") as fh:
                fh.write(json.dumps({"kind": "action", **action.model_dump()}) + "\n")
        return {"ok": True}
