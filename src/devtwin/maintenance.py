"""Housekeeping shared by the CLI and the admin endpoints."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from devtwin.audit import audit
from devtwin.runtime.services import Services


async def gc_all(svc: Services, max_idle_hours: float = 48) -> dict[str, Any]:
    removed: dict[str, list[str]] = {}
    for tc in svc.devtwins.values():
        removed[tc.profile.id] = await tc.worktrees.gc(max_idle_hours * 3600)
    audit("gc.worktrees", removed=removed)

    # STM TTL: drop threads whose newest checkpoint is older than the TTL (never paused-for-approval ones).
    cutoff = datetime.now(UTC) - timedelta(minutes=svc.settings.stm_ttl_minutes)
    latest: dict[str, str] = {}
    async for cp in svc.checkpointer.alist(None):
        tid = cp.config["configurable"]["thread_id"]
        ts = cp.checkpoint.get("ts", "")
        if ts > latest.get(tid, ""):
            latest[tid] = ts
    stale = [t for t, ts in latest.items() if ts and datetime.fromisoformat(ts) < cutoff]
    for tid in stale:
        await svc.checkpointer.adelete_thread(tid)
    audit("gc.checkpoints", deleted=len(stale))
    if hasattr(svc.ledger, "prune"):
        await svc.ledger.prune()
    return {"worktrees_removed": removed, "threads_expired": len(stale)}


async def sync_mirrors(svc: Services) -> dict[str, Any]:
    synced = []
    for tc in svc.devtwins.values():
        for repo in tc.profile.repos:
            host = tc.codehost_for(repo.name)
            env = await host.git_auth_env() if host and hasattr(host, "git_auth_env") else {}
            await tc.worktrees.ensure_bare(repo, env)
            synced.append(f"{tc.profile.id}/{repo.name}")
    audit("mirror.synced", repos=synced)
    return {"synced": synced}
