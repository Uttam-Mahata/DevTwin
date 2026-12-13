"""Serialize publication in the single writer, never the engineering work."""

import asyncio
from pathlib import Path

from devtwin.providers.base import CommandError, run_cmd

_locks: dict[tuple[str, str], asyncio.Lock] = {}


def publication_lock(url: str, target: str) -> asyncio.Lock:
    return _locks.setdefault((url.rstrip("/"), target), asyncio.Lock())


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
