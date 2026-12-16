"""Bare-repo cache + per-thread git worktrees.

Layout (per devtwin, so devtwins never share a checkout or credentials):
  <workspace>/devtwins/<devtwin_id>/bare/<repo>.git
  <workspace>/devtwins/<devtwin_id>/worktrees/<thread_local_id>
  <workspace>/devtwins/<devtwin_id>/sandbox-claude/<thread_local_id>

Deviation from the design doc: the cache is ``git clone --bare`` with an explicit
``+refs/heads/*:refs/remotes/origin/*`` refspec rather than ``--mirror``. A mirror's ``fetch --prune``
would delete the local ``devtwin/*`` branches backing live worktrees, and a mirror remote refuses
refspec pushes. With this layout ``origin/main`` exists exactly as the doc's provision command expects.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path

from devtwin.audit import audit
from devtwin.config import RepoSpec
from devtwin.domain import split_thread_key
from devtwin.providers.base import CommandError, run_cmd

_locks: dict[str, asyncio.Lock] = {}
_lock_refs: dict[str, int] = {}

# Guardrail against staging huge or vendored untracked build artifacts if .gitignore is incomplete.
MAX_UNTRACKED_FILE_BYTES = 5 * 1024 * 1024
BLOCKED_UNTRACKED_DIRS = frozenset({"node_modules", ".venv", "venv", "__pycache__", ".tox"})

# Names the Claude Code sandbox masks with empty files when they don't exist (observed on k3s e2e).
# Valid package.json the worker writes at the worktree root while Claude Code's scrub sandbox runs, so
# bubblewrap binds it read-only instead of masking a missing one as an empty file (which breaks builds
# in subdirectories). Must match ROOT_PACKAGE_STUB in worker/src/index.mjs.
ROOT_PACKAGE_STUB = '{"private": true, "description": "DevTwin sandbox stub, removed after the run"}\n'

SANDBOX_PLACEHOLDERS = frozenset({
    ".env", ".env.local", ".env.development", ".env.development.local", ".env.production",
    ".env.production.local", ".env.test", ".env.test.local", ".gitmodules", ".npmrc", ".yarnrc",
    ".yarnrc.yml", "bunfig.toml", "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
})


@contextlib.asynccontextmanager
async def _bare_lock(key: str) -> AsyncIterator[None]:
    """Per-repo async lock that evicts its registry entry once no coroutines hold or await it."""
    lock = _locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _locks[key] = lock
    _lock_refs[key] = _lock_refs.get(key, 0) + 1
    try:
        async with lock:
            yield
    finally:
        remaining = _lock_refs.get(key, 1) - 1
        if remaining <= 0:
            _lock_refs.pop(key, None)
            if not lock.locked() and _locks.get(key) is lock:
                _locks.pop(key, None)
        else:
            _lock_refs[key] = remaining


class WorktreeManager:
    def __init__(self, workspace: Path, devtwin_id: str, git_env: dict[str, str] | None = None):
        self.root = Path(workspace) / "devtwins" / devtwin_id
        self.bare_dir = self.root / "bare"
        self.wt_dir = self.root / "worktrees"
        self.claude_dir = self.root / "sandbox-claude"
        self.git_env = git_env or {}

    def bare(self, repo: RepoSpec) -> Path:
        return self.bare_dir / f"{repo.name}.git"

    async def ensure_bare(self, repo: RepoSpec, env: dict[str, str] | None = None) -> Path:
        path = self.bare(repo)
        async with _bare_lock(str(path)):
            env = {**self.git_env, **(env or {})}
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                await run_cmd(["git", "clone", "--bare", repo.url, str(path)], env=env, timeout=600)
                await run_cmd(["git", "-C", str(path), "config", "remote.origin.fetch",
                               "+refs/heads/*:refs/remotes/origin/*"])
            await run_cmd(["git", "-C", str(path), "fetch", "--prune", "origin"], env=env, timeout=600)
        return path

    def path_for(self, thread_id: str) -> Path:
        return self.wt_dir / split_thread_key(thread_id)[1]

    def branch_for(self, thread_id: str) -> str:
        return f"devtwin/{split_thread_key(thread_id)[1]}"

    async def provision(self, repo: RepoSpec, thread_id: str, env: dict[str, str] | None = None,
                        standalone: bool = False) -> Path:
        """Per-thread checkout on branch ``devtwin/<thread>``.

        ``standalone=False``: a git worktree of the bare cache (design doc default).
        ``standalone=True``: a self-contained clone (hard-linked objects) whose ``.git`` lives inside the
        directory, so it can be mounted alone into a sandbox without exposing the bare cache.
        """
        wt = self.path_for(thread_id)
        if (wt / ".git").exists():
            await self.drop_sandbox_artifacts(wt)
            wt.touch()
            return wt
        bare = await self.ensure_bare(repo, env)
        wt.parent.mkdir(parents=True, exist_ok=True)
        branch = self.branch_for(thread_id)
        if not standalone:
            await run_cmd(["git", "-C", str(bare), "worktree", "add", "-B", branch, str(wt), repo.base_ref],
                          timeout=300)
            return wt
        await run_cmd(["git", "clone", "-q", "--local", "--no-checkout", str(bare), str(wt)], timeout=300)
        # The bare cache tracks the real remote under refs/remotes/origin/*; copy those (not its stale heads).
        await run_cmd(["git", "-C", str(wt), "fetch", "-q", "origin", "+refs/remotes/origin/*:refs/remotes/origin/*"],
                      timeout=300)
        await run_cmd(["git", "-C", str(wt), "checkout", "-q", "-B", branch, repo.base_ref], timeout=300)
        # origin stays pointed at the bare cache path; it is not mounted in the sandbox, so it's unreachable there.
        return wt

    async def drop_sandbox_artifacts(self, wt: Path) -> list[str]:
        """Remove empty placeholder files Claude Code's Bash sandbox (bubblewrap) creates to mask
        protected paths (.env, .npmrc, package.json, ...). They must never be committed or left behind."""
        out = await run_cmd(["git", "-C", str(wt), "ls-files", "--others", "--exclude-standard", "-z"])
        candidates: set[str] = {rel for rel in filter(None, out.split("\0")) if Path(rel).name in SANDBOX_PLACEHOLDERS}

        # Also catch gitignored 0-byte placeholders in the worktree root (e.g. `.env` in `.gitignore`)
        # without descending into large ignored directories like `node_modules/`.
        root_empty = [
            name
            for name in SANDBOX_PLACEHOLDERS
            if (p := wt / name).exists() and not p.is_symlink() and p.is_file() and p.stat().st_size == 0
        ]
        if root_empty:
            tracked_out = await run_cmd(["git", "-C", str(wt), "ls-files", "-z", "--", *root_empty])
            tracked = set(filter(None, tracked_out.split("\0")))
            candidates.update(name for name in root_empty if name not in tracked)

        dropped: list[str] = []
        # A root package.json stub left behind by a worker that crashed before its own cleanup.
        stub = wt / "package.json"
        if not stub.is_symlink() and stub.is_file() and stub.read_text(errors="replace") == ROOT_PACKAGE_STUB:
            tracked_out = await run_cmd(["git", "-C", str(wt), "ls-files", "-z", "--", "package.json"])
            if not tracked_out.strip("\0"):
                stub.unlink()
                dropped.append("package.json")
        for rel in sorted(candidates):
            p = wt / rel
            if not p.is_symlink() and p.is_file() and p.stat().st_size == 0:
                p.unlink()
                dropped.append(rel)
        return dropped

    async def _stage_safe(self, wt: Path) -> list[str]:
        """Stage tracked changes and safe untracked files, skipping oversized or build-dir artifacts."""
        out = await run_cmd(["git", "-C", str(wt), "ls-files", "--others", "--exclude-standard", "-z"])
        allowed: list[str] = []
        skipped: list[str] = []
        for rel in filter(None, out.split("\0")):
            parts = Path(rel).parts
            p = wt / rel
            blocked_dir = next((part for part in parts[:-1] if part in BLOCKED_UNTRACKED_DIRS), None)
            if blocked_dir:
                skipped.append(rel)
                audit("worktree.artifact_skipped", path=rel, reason=f"blocked_dir:{blocked_dir}")
                continue
            if p.is_file():
                size = p.stat().st_size
                if size > MAX_UNTRACKED_FILE_BYTES:
                    skipped.append(rel)
                    audit("worktree.artifact_skipped", path=rel, reason="file_too_large", size_bytes=size)
                    continue
            allowed.append(rel)

        if not skipped:
            await run_cmd(["git", "-C", str(wt), "add", "-A"])
            return []

        await run_cmd(["git", "-C", str(wt), "add", "-u"])
        if allowed:
            await run_cmd(["git", "-C", str(wt), "add", "--", *allowed])
        return skipped

    async def commit_all(self, wt: Path, message: str, author_name: str, author_email: str) -> bool:
        await self.drop_sandbox_artifacts(wt)
        await self._stage_safe(wt)
        try:
            await run_cmd(["git", "-C", str(wt), "diff", "--cached", "--quiet"])
            return False  # nothing staged
        except CommandError:
            pass
        await run_cmd(["git", "-C", str(wt), "-c", f"user.name={author_name}", "-c", f"user.email={author_email}",
                       "commit", "-m", message.splitlines()[0][:200] or "devtwin: update"])
        return True

    async def diff_stat(self, wt: Path, base_ref: str) -> str:
        return (await run_cmd(["git", "-C", str(wt), "diff", "--stat", f"{base_ref}...HEAD"])).strip()

    async def remove(self, thread_id: str) -> None:
        wt = self.path_for(thread_id)
        if not wt.exists():
            claude_state = self.claude_dir / wt.name
            if claude_state.exists():
                shutil.rmtree(claude_state, ignore_errors=True)
            return
        await self._remove_path(wt)

    async def _remove_path(self, wt: Path) -> None:
        for bare in self.bare_dir.glob("*.git"):
            try:
                await run_cmd(["git", "-C", str(bare), "worktree", "remove", "--force", str(wt)])
                break
            except CommandError:
                continue
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
        claude_state = self.claude_dir / wt.name
        if claude_state.exists():
            shutil.rmtree(claude_state, ignore_errors=True)
        for bare in self.bare_dir.glob("*.git"):
            await run_cmd(["git", "-C", str(bare), "worktree", "prune"])

    async def gc(self, max_idle_s: float = 48 * 3600, protected_threads: set[str] | None = None) -> list[str]:
        removed: list[str] = []
        if not self.wt_dir.exists():
            return removed
        protected: set[str] = set()
        for tid in protected_threads or ():
            _, local = split_thread_key(tid)
            protected.add(local or tid)
            protected.add(tid)

        now = time.time()
        for wt in self.wt_dir.iterdir():
            if not wt.is_dir() or wt.name in protected:
                continue
            if now - wt.stat().st_mtime > max_idle_s:
                await self._remove_path(wt)
                removed.append(wt.name)
        return removed
