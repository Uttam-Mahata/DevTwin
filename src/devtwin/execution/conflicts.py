"""Serialize publication in the single writer, never the engineering work."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from devtwin.providers.base import CommandError, run_cmd

_MAX_LOCKS = 256
_locks: dict[tuple[str, str], asyncio.Lock] = {}
_lock_refs: dict[tuple[str, str], int] = {}


class _EvictingLock:
    """Async lock proxy that evicts its registry entry once unlocked and unreferenced."""

    def __init__(self, key: tuple[str, str], lock: asyncio.Lock):
        self._key = key
        self._lock = lock

    def locked(self) -> bool:
        return self._lock.locked()

    async def acquire(self) -> bool:
        _lock_refs[self._key] = _lock_refs.get(self._key, 0) + 1
        try:
            return await self._lock.acquire()
        except BaseException:
            self._dec_ref()
            raise

    def release(self) -> None:
        self._lock.release()
        self._dec_ref()

    def _dec_ref(self) -> None:
        remaining = _lock_refs.get(self._key, 1) - 1
        if remaining <= 0:
            _lock_refs.pop(self._key, None)
            if not self._lock.locked() and _locks.get(self._key) is self._lock:
                _locks.pop(self._key, None)
        else:
            _lock_refs[self._key] = remaining

    async def __aenter__(self) -> _EvictingLock:
        await self.acquire()
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _evict_idle_locks() -> None:
    if len(_locks) < _MAX_LOCKS:
        return
    idle = [k for k, lk in _locks.items() if not lk.locked() and _lock_refs.get(k, 0) <= 0]
    for k in idle:
        _locks.pop(k, None)
        _lock_refs.pop(k, None)


def publication_lock(url: str, target: str) -> _EvictingLock:
    key = (url.rstrip("/"), target)
    lock = _locks.get(key)
    if lock is None:
        _evict_idle_locks()
        lock = asyncio.Lock()
        _locks[key] = lock
    return _EvictingLock(key, lock)


class MergeConflict(RuntimeError):
    """The proposal cannot be merged cleanly with a named remote branch."""


async def check_proposal(worktree: Path, url: str, target: str, peers: list[str],
                         env: dict[str, str] | None = None) -> str:
    """Return the checked commit, without changing HEAD, index or tracked refs.

    Fetch directly from the code host. A sandbox checkout's origin is a local
    cache, and the cached base may predate a long wait for owner approval.
    """
    head = (await run_cmd(["git", "rev-parse", "HEAD"], cwd=worktree)).strip()
    for branch in [*sorted(set(peers)), target]:
        ref = f"refs/heads/{branch}"
        await run_cmd(["git", "check-ref-format", ref], cwd=worktree)
        await run_cmd(["git", "fetch", "--no-tags", "--no-recurse-submodules", url, ref],
                      cwd=worktree, env=env, timeout=180)
        try:
            await run_cmd(["git", "merge-tree", "--write-tree", "FETCH_HEAD", head], cwd=worktree)
        except CommandError as exc:
            if exc.code != 1:
                raise
            raise MergeConflict(branch) from exc
    return head
