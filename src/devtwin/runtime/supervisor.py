"""Ingestion supervisor: fans in every devtwin's channels, filters, de-duplicates, serialises per thread,
and drives the graph (new turns and HITL resumes)."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from typing import Any

from langgraph.types import Command as LGCommand

from devtwin.audit import audit
from devtwin.domain import ConversationKind, InboundEvent, split_thread_key
from devtwin.runtime import commands
from devtwin.runtime.services import Services, DevTwinContext

log = logging.getLogger(__name__)


def _log_failure(t: asyncio.Task) -> None:
    if not t.cancelled() and (exc := t.exception()):
        log.error("background turn failed", exc_info=exc)
        audit("task.failed", error=repr(exc))


class Supervisor:
    def __init__(self, svc: Services, graph):
        self.svc = svc
        self.graph = graph
        self._locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- helpers
    def _cfg(self, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    async def _paused(self, thread_id: str) -> bool:
        snap = await self.graph.aget_state(self._cfg(thread_id))
        return bool(snap and snap.next and "hitl_gate" in snap.next)

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)
        t.add_done_callback(_log_failure)

    async def drain(self) -> None:
        """Wait for in-flight background turns (tests, graceful shutdown)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # ---------------------------------------------------------------- inbound
    async def handle(self, ev: InboundEvent) -> str:
        """Filter + dispatch one event. Returns a short disposition (useful for tests / HTTP)."""
        tc = self.svc.devtwin(ev.devtwin_id)
        p = tc.profile
        from_owner = ev.sender_id.lower() == p.owner_email.lower()

        if not await self.svc.ledger.first_seen(p.id, f"{ev.provider}:{ev.event_id}"):
            return "duplicate"
        if ev.conversation == ConversationKind.SELF:
            if not from_owner:
                audit("ingest.drop", reason="non-owner in self-DM", devtwin_id=p.id)
                return "dropped"
            cmd = commands.parse(ev.text)
            if not cmd:
                return "dropped"
            return await self.command(tc, cmd)
        if from_owner:
            audit("ingest.drop", reason="self-authored", devtwin_id=p.id, thread_id=ev.thread_id)
            return "dropped"

        if await self._paused(ev.thread_id):
            # Don't abandon the pending approval: park the message and run it after the decision.
            await self.svc.store.aput(("devtwin", p.id, "backlog", split_thread_key(ev.thread_id)[1]), ev.event_id,
                                      {"event": ev.model_dump(mode="json")})
            audit("ingest.backlogged", devtwin_id=p.id, thread_id=ev.thread_id)
            return "backlogged"
        self._spawn(self.run_turn(ev))
        return "accepted"

    async def run_turn(self, ev: InboundEvent) -> dict[str, Any]:
        async with self._locks[ev.thread_id]:
            if await self._paused(ev.thread_id):
                await self.svc.store.aput(("devtwin", ev.devtwin_id, "backlog", split_thread_key(ev.thread_id)[1]),
                                          ev.event_id, {"event": ev.model_dump(mode="json")})
                return {"backlogged": True}
            inp = {
                "devtwin_id": ev.devtwin_id, "thread_id": ev.thread_id, "source": ev.provider,
                "conversation": ev.conversation.value, "target_space_or_repo": ev.target,
                "reply_thread_key": ev.reply_ref, "sender_email": ev.sender_id, "event_id": ev.event_id,
                "inbound": ev.model_dump(mode="json"),
            }
            audit("graph.start", devtwin_id=ev.devtwin_id, thread_id=ev.thread_id, event_id=ev.event_id)
            return await self.graph.ainvoke(inp, self._cfg(ev.thread_id))

    # ---------------------------------------------------------------- commands / resume
    async def command(self, tc: DevTwinContext, cmd: commands.Command) -> str:
        p = tc.profile
        if cmd.name == "remember":
            await self.svc.memory.remember(p, cmd.text, scope=cmd.scope, team=cmd.team)
            audit("memory.remember", devtwin_id=p.id, scope=cmd.scope, team=cmd.team)
            await tc.command_channel.notify_owner(f"🧠 remembered ({'team' if cmd.team else 'personal'}/{cmd.scope})")
            return "remembered"
        devtwin_id, _ = split_thread_key(cmd.thread_id)
        if devtwin_id != p.id:
            audit("hitl.denied", reason="thread belongs to another devtwin", devtwin_id=p.id, thread_id=cmd.thread_id)
            return "forbidden"
        decision = {"decision": "approve" if cmd.name == "approve" else "reject", "text": cmd.text or None}
        if cmd.name == "reject":
            decision["text"] = None
            decision["reason"] = cmd.text
        self._spawn(self.resume(cmd.thread_id, decision))
        return "resuming"

    async def resume(self, thread_id: str, decision: dict[str, Any]) -> dict[str, Any] | None:
        async with self._locks[thread_id]:
            if not await self._paused(thread_id):
                audit("hitl.stale", thread_id=thread_id)
                return None
            out = await self.graph.ainvoke(LGCommand(resume=decision), self._cfg(thread_id))
        await self._drain_backlog(thread_id)
        return out

    async def _drain_backlog(self, thread_id: str) -> None:
        devtwin_id, local = split_thread_key(thread_id)
        ns = ("devtwin", devtwin_id, "backlog", local)
        for item in await self.svc.store.asearch(ns, limit=100):
            await self.svc.store.adelete(ns, item.key)
            await self.run_turn(InboundEvent.model_validate(item.value["event"]))

    async def resume_pending(self) -> int:
        """After a restart: re-run threads whose last checkpoint was mid-graph (not paused at HITL)."""
        n = 0
        seen: set[str] = set()
        async for cp in self.svc.checkpointer.alist(None):
            tid = cp.config["configurable"]["thread_id"]
            if tid in seen:
                continue
            seen.add(tid)
            snap = await self.graph.aget_state(self._cfg(tid))
            if snap.next and "hitl_gate" not in snap.next:
                audit("recovery.resume", thread_id=tid, next=list(snap.next))
                self._spawn(self._resume_crashed(tid))
                n += 1
        return n

    async def _resume_crashed(self, tid: str) -> None:
        async with self._locks[tid]:
            await self.graph.ainvoke(None, self._cfg(tid))

    # ---------------------------------------------------------------- main loop
    async def _consume(self, tc: DevTwinContext, name: str) -> None:
        ch = tc.channels[name]
        backoff = 1.0
        while True:
            try:
                async for ev in ch.events():
                    backoff = 1.0
                    try:
                        await self.handle(ev)
                    except Exception:
                        log.exception("handling event failed")
                return  # stream ended normally (webhook-only provider)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("channel %s/%s crashed; restarting in %.0fs", tc.profile.id, name, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)

    async def run_forever(self) -> None:
        await self.resume_pending()
        consumers = [asyncio.create_task(self._consume(tc, name))
                     for tc in self.svc.devtwins.values() for name in tc.channels]
        try:
            await asyncio.gather(*consumers)
            await asyncio.Event().wait()
        finally:
            for c in consumers:
                c.cancel()
