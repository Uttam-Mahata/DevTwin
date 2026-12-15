"""Ingestion supervisor: fans in every devtwin's channels, filters, de-duplicates, serialises per thread,
enforces budgets and concurrency limits, and drives the graph (new turns and HITL resumes)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import UTC, datetime
from typing import Any

from langgraph.types import Command as LGCommand

from devtwin.audit import audit
from devtwin.domain import ConversationKind, InboundEvent, split_thread_key
from devtwin.runtime import commands
from devtwin.runtime.locks import LockProvider, MemoryLockProvider
from devtwin.runtime.services import DevTwinContext, Services
from devtwin.runtime.telemetry import AuditTelemetryProvider, TelemetryProvider

log = logging.getLogger(__name__)


def _log_failure(t: asyncio.Task) -> None:
    if not t.cancelled() and (exc := t.exception()):
        log.error("background turn failed", exc_info=exc)
        audit("task.failed", error=repr(exc))


class Supervisor:
    def __init__(self, svc: Services, graph):
        self.svc = svc
        self.graph = graph
        self._fallback_locks = MemoryLockProvider()
        self._fallback_telemetry = AuditTelemetryProvider()
        self._tasks: set[asyncio.Task] = set()

    # ---------------------------------------------------------------- helpers
    def _locks(self) -> LockProvider:
        return getattr(self.svc, "locks", None) or self._fallback_locks

    def _telemetry(self) -> TelemetryProvider:
        return getattr(self.svc, "telemetry", None) or self._fallback_telemetry

    def _cfg(self, thread_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": thread_id}}

    async def _paused(self, thread_id: str) -> bool:
        snap = await self.graph.aget_state(self._cfg(thread_id))
        return bool(snap and snap.next and "hitl_gate" in snap.next)

    async def _set_thread_status(self, devtwin_id: str, thread_id: str, status: str) -> None:
        if hasattr(self.svc.ledger, "upsert_thread"):
            await self.svc.ledger.upsert_thread(devtwin_id, thread_id, status)

    async def _ack_intake(self, ev: InboundEvent, intake_id: int | None) -> None:
        if intake_id is not None and hasattr(self.svc.ledger, "ack_event"):
            await self.svc.ledger.ack_event(intake_id)
        elif hasattr(self.svc.ledger, "ack_event_by_key"):
            await self.svc.ledger.ack_event_by_key(ev.devtwin_id, f"{ev.provider}:{ev.event_id}")

    async def _put_backlog(self, ev: InboundEvent) -> None:
        await self.svc.store.aput(
            ("devtwin", ev.devtwin_id, "backlog", split_thread_key(ev.thread_id)[1]),
            ev.event_id,
            {"event": ev.model_dump(mode="json"), "queued_at": datetime.now(UTC).isoformat()},
        )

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
        event_key = f"{ev.provider}:{ev.event_id}"

        if ev.conversation == ConversationKind.SELF or from_owner:
            if not await self.svc.ledger.first_seen(p.id, event_key):
                return "duplicate"
            if ev.conversation == ConversationKind.SELF:
                if not from_owner:
                    audit("ingest.drop", reason="non-owner in self-DM", devtwin_id=p.id)
                    return "dropped"
                cmd = commands.parse(ev.text)
                if not cmd:
                    return "dropped"
                return await self.command(tc, cmd)
            audit("ingest.drop", reason="self-authored", devtwin_id=p.id, thread_id=ev.thread_id)
            return "dropped"

        # Atomic deduplication + durable intake enqueue so a crash before first checkpoint never drops work.
        if hasattr(self.svc.ledger, "enqueue_event"):
            enqueued = await self.svc.ledger.enqueue_event(p.id, event_key, ev.model_dump(mode="json"))
        else:
            enqueued = await self.svc.ledger.first_seen(p.id, event_key)
        if not enqueued:
            return "duplicate"

        self._telemetry().inc("devtwin_events_ingested_total", devtwin_id=p.id, provider=ev.provider)

        if await self._paused(ev.thread_id):
            # Don't abandon the pending approval: park the message and run it after the decision.
            await self._put_backlog(ev)
            await self._ack_intake(ev, None)
            audit("ingest.backlogged", devtwin_id=p.id, thread_id=ev.thread_id)
            return "backlogged"
        self._spawn(self.run_turn(ev))
        return "accepted"

    async def run_turn(self, ev: InboundEvent, *, intake_id: int | None = None) -> dict[str, Any]:
        tc = self.svc.devtwin(ev.devtwin_id)
        async with self._locks().acquire(ev.thread_id):
            if await self._paused(ev.thread_id):
                await self._put_backlog(ev)
                await self._ack_intake(ev, intake_id)
                return {"backlogged": True}

            daily_cap = float(getattr(tc.profile.budgets, "daily_budget_usd", 20.0))
            if daily_cap > 0 and hasattr(self.svc.ledger, "daily_spend"):
                spent = await self.svc.ledger.daily_spend(ev.devtwin_id)
                if spent >= daily_cap:
                    audit(
                        "budget.exceeded",
                        devtwin_id=ev.devtwin_id,
                        thread_id=ev.thread_id,
                        spent_usd=spent,
                        daily_cap_usd=daily_cap,
                    )
                    self._telemetry().inc("devtwin_budget_exceeded_total", devtwin_id=ev.devtwin_id)
                    await self._ack_intake(ev, intake_id)
                    return {"budget_exceeded": True, "spent_usd": spent}

            inp = {
                "devtwin_id": ev.devtwin_id, "thread_id": ev.thread_id, "source": ev.provider,
                "conversation": ev.conversation.value, "target_space_or_repo": ev.target,
                "reply_thread_key": ev.reply_ref, "sender_email": ev.sender_id, "event_id": ev.event_id,
                "inbound": ev.model_dump(mode="json"),
            }
            audit("graph.start", devtwin_id=ev.devtwin_id, thread_id=ev.thread_id, event_id=ev.event_id)
            await self._set_thread_status(ev.devtwin_id, ev.thread_id, "running")
            sem = getattr(tc, "semaphore", None)
            sem_cm = sem if sem is not None else contextlib.nullcontext()
            try:
                with self._telemetry().span("devtwin_turn", devtwin_id=ev.devtwin_id, provider=ev.provider):
                    async with sem_cm:
                        out = await self.graph.ainvoke(inp, self._cfg(ev.thread_id))
            except Exception:
                await self._set_thread_status(ev.devtwin_id, ev.thread_id, "failed")
                raise
            status = "paused" if await self._paused(ev.thread_id) else "done"
            await self._set_thread_status(ev.devtwin_id, ev.thread_id, status)
            await self._ack_intake(ev, intake_id)
            return out

    # ---------------------------------------------------------------- commands / resume
    async def command(self, tc: DevTwinContext, cmd: commands.Command) -> str:
        p = tc.profile
        if cmd.name == "remember":
            await self.svc.memory.remember(p, cmd.text, scope=cmd.scope, team=cmd.team)
            audit("memory.remember", devtwin_id=p.id, scope=cmd.scope, team=cmd.team)
            await tc.command_channel.notify_owner(f"🧠 remembered ({'team' if cmd.team else 'personal'}/{cmd.scope})")
            return "remembered"
        if cmd.name == "tasks":
            tasks = await self.svc.memory.list_recent_tasks(p, tc.team, limit=cmd.limit)
            audit("memory.tasks", devtwin_id=p.id, count=len(tasks), limit=cmd.limit)
            if not tasks:
                await tc.command_channel.notify_owner("📋 No completed tasks recorded yet.")
            else:
                lines = [f"📋 *Recent tasks* ({len(tasks)}):"]
                for t in tasks:
                    ts = str(t.get("completed_at") or "")[:19].replace("T", " ")
                    tid = t.get("thread_id", "")
                    intent = t.get("intent", "")
                    outcome = t.get("outcome", "")
                    repo = t.get("repo") or ""
                    pr_url = t.get("pr_url") or ""
                    raw_summary = str(
                        t.get("problem") or t.get("request_summary") or t.get("reply_summary") or ""
                    )
                    summary_lines = raw_summary.splitlines()
                    summary = summary_lines[0][:120] if summary_lines else ""
                    head = f"• `{tid}` [{outcome}/{intent}]"
                    if repo:
                        head += f" ({repo})"
                    if ts:
                        head += f" — {ts}"
                    if summary:
                        head += f": {summary}"
                    if pr_url:
                        head += f" ({pr_url})"
                    lines.append(head)
                await tc.command_channel.notify_owner("\n".join(lines))
            return "tasks"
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
        devtwin_id, _ = split_thread_key(thread_id)
        async with self._locks().acquire(thread_id):
            if not await self._paused(thread_id):
                audit("hitl.stale", thread_id=thread_id)
                return None
            await self._set_thread_status(devtwin_id, thread_id, "running")
            try:
                out = await self.graph.ainvoke(LGCommand(resume=decision), self._cfg(thread_id))
            except Exception:
                await self._set_thread_status(devtwin_id, thread_id, "failed")
                raise
            status = "paused" if await self._paused(thread_id) else "done"
            await self._set_thread_status(devtwin_id, thread_id, status)
        await self._drain_backlog(thread_id)
        return out

    async def _drain_backlog(self, thread_id: str) -> None:
        devtwin_id, local = split_thread_key(thread_id)
        ns = ("devtwin", devtwin_id, "backlog", local)
        items = list(await self.svc.store.asearch(ns, limit=100))
        items.sort(key=lambda it: (it.value.get("queued_at", ""), str(getattr(it, "created_at", "")), it.key))
        for item in items:
            if await self._paused(thread_id):
                break
            await self.svc.store.adelete(ns, item.key)
            res = await self.run_turn(InboundEvent.model_validate(item.value["event"]))
            if res.get("backlogged"):
                break

    async def resume_pending(self) -> int:
        """After a restart: re-run threads indexed as ``running`` (not paused at HITL) and drain durable intake."""
        n = 0
        if hasattr(self.svc.ledger, "list_threads"):
            running = await self.svc.ledger.list_threads(statuses=("running",))
            for rec in running:
                tid = rec["thread_id"]
                devtwin_id = rec["devtwin_id"]
                snap = await self.graph.aget_state(self._cfg(tid))
                if snap.next and "hitl_gate" not in snap.next:
                    audit("recovery.resume", thread_id=tid, next=list(snap.next))
                    self._spawn(self._resume_crashed(devtwin_id, tid))
                    n += 1
                elif snap.next and "hitl_gate" in snap.next:
                    await self._set_thread_status(devtwin_id, tid, "paused")
                else:
                    await self._set_thread_status(devtwin_id, tid, "done")

        if hasattr(self.svc.ledger, "claim_event"):
            while (item := await self.svc.ledger.claim_event()) is not None:
                ev = InboundEvent.model_validate(item["payload"])
                audit("recovery.intake", devtwin_id=ev.devtwin_id, thread_id=ev.thread_id, event_id=ev.event_id)
                self._spawn(self.run_turn(ev, intake_id=item["id"]))
                n += 1
        return n

    async def _resume_crashed(self, devtwin_id: str, tid: str) -> None:
        async with self._locks().acquire(tid):
            try:
                await self.graph.ainvoke(None, self._cfg(tid))
            except Exception:
                await self._set_thread_status(devtwin_id, tid, "failed")
                raise
            status = "paused" if await self._paused(tid) else "done"
            await self._set_thread_status(devtwin_id, tid, status)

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
