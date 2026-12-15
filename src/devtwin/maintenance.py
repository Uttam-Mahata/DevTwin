"""Housekeeping shared by the CLI and the admin endpoints."""

from __future__ import annotations

import inspect
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from devtwin.audit import audit
from devtwin.domain import split_thread_key
from devtwin.runtime.services import Services

log = logging.getLogger(__name__)


def _is_checkpoint_paused(cp: Any) -> bool:
    """Detect a checkpoint paused at ``hitl_gate`` (interrupt pending)."""
    if cp is None:
        return False
    pending = getattr(cp, "pending_writes", None) or []
    for write in pending:
        # pending_writes entries are (task_id, channel, value)
        if len(write) >= 2 and write[1] == "__interrupt__":
            return True
    checkpoint = getattr(cp, "checkpoint", None) or {}
    ch_vals = checkpoint.get("channel_values") or {}
    return any(k.endswith(":hitl_gate") or k == "hitl_gate" for k in ch_vals)


async def gc_all(svc: Services, max_idle_hours: float = 48) -> dict[str, Any]:
    cutoff = datetime.now(UTC) - timedelta(minutes=svc.settings.stm_ttl_minutes)

    paused_threads: set[str] = set()
    stale: list[str] = []
    retained: list[str] = []

    indexed_threads = await svc.ledger.list_threads() if hasattr(svc.ledger, "list_threads") else []
    if indexed_threads:
        for rec in indexed_threads:
            tid = rec["thread_id"]
            status = rec["status"]
            if status == "paused":
                paused_threads.add(tid)
                retained.append(tid)
                continue
            updated = rec.get("updated_at")
            if status in ("done", "failed") and updated is not None and updated < cutoff:
                # Double-check checkpointer in case thread was paused out-of-band.
                cp = await svc.checkpointer.aget_tuple({"configurable": {"thread_id": tid}})
                if _is_checkpoint_paused(cp):
                    paused_threads.add(tid)
                    retained.append(tid)
                else:
                    stale.append(tid)
            else:
                retained.append(tid)
    else:
        # Fallback when thread index has no entries (e.g., direct checkpointer usage in tests).
        latest: dict[str, tuple[str, Any]] = {}
        async for cp in svc.checkpointer.alist(None):
            tid = cp.config["configurable"]["thread_id"]
            ts = cp.checkpoint.get("ts", "")
            if tid not in latest or ts > latest[tid][0]:
                latest[tid] = (ts, cp)
        for tid, (ts, cp) in latest.items():
            if _is_checkpoint_paused(cp):
                paused_threads.add(tid)
                retained.append(tid)
            elif ts and datetime.fromisoformat(ts) < cutoff:
                stale.append(tid)
            else:
                retained.append(tid)

    # Worktree GC: explicitly protect all worktrees belonging to paused HITL threads.
    removed: dict[str, list[str]] = {}
    for tc in svc.devtwins.values():
        protected_local = {
            split_thread_key(tid)[1]
            for tid in paused_threads
            if split_thread_key(tid)[0] == tc.profile.id
        }
        sig = inspect.signature(tc.worktrees.gc)
        if "protected_threads" in sig.parameters:
            removed[tc.profile.id] = await tc.worktrees.gc(max_idle_hours * 3600, protected_threads=protected_local)
        else:
            removed[tc.profile.id] = await tc.worktrees.gc(max_idle_hours * 3600)
    audit("gc.worktrees", removed=removed, protected=len(paused_threads))

    # Expire stale non-paused threads.
    for tid in stale:
        await svc.checkpointer.adelete_thread(tid)
        if hasattr(svc.ledger, "delete_thread_record"):
            await svc.ledger.delete_thread_record(tid)
    audit("gc.checkpoints", deleted=len(stale), protected=len(paused_threads))

    # Prune historical checkpoints on retained threads when supported.
    pruned = 0
    if retained and hasattr(svc.checkpointer, "aprune"):
        try:
            await svc.checkpointer.aprune(retained, strategy="keep_latest")
            pruned = len(retained)
        except (TypeError, NotImplementedError) as exc:
            log.debug("checkpointer.aprune skipped: %s", exc)

    # Sweep orphan sandbox pods/secrets when supported by the worker backend.
    orphans_swept = 0
    if hasattr(svc.bridge, "sweep_orphans"):
        try:
            orphans_swept = int(await svc.bridge.sweep_orphans() or 0)
        except Exception as exc:
            log.warning("bridge.sweep_orphans failed: %s", exc)
            audit("gc.sweep_orphans_failed", error=str(exc))

    if hasattr(svc.ledger, "prune"):
        await svc.ledger.prune()

    return {
        "worktrees_removed": removed,
        "threads_expired": len(stale),
        "threads_protected": len(paused_threads),
        "threads_pruned": pruned,
        "orphans_swept": orphans_swept,
    }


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
