import asyncio
import subprocess
from unittest.mock import AsyncMock

import pytest

from devtwin.config import RepoSpec
from devtwin.execution.conflicts import MergeConflict, publication_lock
from devtwin.execution.conflicts import _locks as conflict_locks
from devtwin.providers.azdo import AzureDevOpsCodeHost
from devtwin.providers.base import CommandError
from devtwin.providers.local import LocalCodeHost


def git(path, *args):
    return subprocess.check_output(
        ["git", "-c", "user.name=Tester", "-c", "user.email=test@example.org",
         "-c", "commit.gpgsign=false", *args], cwd=path, text=True,
    ).strip()


def change(path, content, filename="auth.py"):
    (path / filename).write_text(content + "\n")
    git(path, "add", filename)
    git(path, "commit", "-qm", content)


@pytest.fixture
def tickets(tmp_path):
    remote, first, second = (tmp_path / name for name in ("remote", "first", "second"))
    git(tmp_path, "init", "-b", "main", str(remote))
    change(remote, "base")
    git(tmp_path, "clone", str(remote), str(first))
    git(first, "worktree", "add", "-b", "second", str(second))
    change(first, "login")
    return RepoSpec(name="svc", url=str(remote)), remote, first, second


async def test_target_changed_during_approval(tickets):
    repo, remote, first, _ = tickets
    change(remote, "mfa")
    before = git(first, "rev-parse", "HEAD")
    with pytest.raises(MergeConflict, match="main"):
        await LocalCodeHost(None, {}).create_draft_pr(repo, first, "devtwin/a", "fix", "")
    assert git(first, "rev-parse", "HEAD") == before
    assert not git(first, "status", "--porcelain")
    assert not git(remote, "branch", "--list", "devtwin/*")


async def test_missing_target_fails_closed(tickets):
    repo, remote, first, _ = tickets
    repo.base_ref = "origin/release/missing"
    with pytest.raises(CommandError):
        await LocalCodeHost(None, {}).create_draft_pr(repo, first, "devtwin/a", "fix", "")
    assert not git(remote, "branch", "--list", "devtwin/*")


@pytest.mark.parametrize("overlap", [True, False])
async def test_concurrent_publication(tickets, overlap):
    repo, remote, first, second = tickets
    change(second, "mfa", "auth.py" if overlap else "billing.py")
    active = []

    async def az(*args):
        assert args[args.index("--target-branch") + 1] == "main"
        if args[2] == "list":
            return active.copy()
        assert args[2] == "create"
        branch = args[args.index("--source-branch") + 1]
        active.append({"sourceRefName": f"refs/heads/{branch}"})
        return {"pullRequestId": len(active)}

    def publish(path):
        host = AzureDevOpsCodeHost(None, {"organization": "org", "project": "project"})
        host.git_auth_env = AsyncMock(return_value={})
        host.az = az
        return host.create_draft_pr(repo, path, f"devtwin/{path.name}", "fix", "")

    results = await asyncio.gather(publish(first), publish(second), return_exceptions=True)
    assert sum(isinstance(r, MergeConflict) for r in results) == int(overlap)
    assert sum(isinstance(r, dict) for r in results) == len(active) == (1 if overlap else 2)
    assert len(git(remote, "branch", "--list", "devtwin/*").splitlines()) == len(active)


async def test_peer_filter_and_pagination():
    host = AzureDevOpsCodeHost(None, {"organization": "org", "project": "project"})
    host.az = AsyncMock(side_effect=[
        [{"sourceRefName": "refs/heads/other"}] * 100,
        [{"sourceRefName": "refs/heads/devtwin/current"},
         {"sourceRefName": "refs/heads/devtwin/fork", "forkSource": {"id": 1}},
         {"sourceRefName": "refs/heads/devtwin/peer"}],
    ])
    repo = RepoSpec(name="svc", url="remote")
    assert await host._active_peers(repo, "main", "devtwin/current") == ["devtwin/peer"]
    args = host.az.call_args.args
    assert args[args.index("--skip") + 1] == "100"


async def test_publication_lock_serializes_and_evicts():
    url = "https://example.org/org/repo/"
    key = ("https://example.org/org/repo", "main")
    order: list[str] = []

    async def worker(tag: str) -> None:
        async with publication_lock(url, "main"):
            assert key in conflict_locks
            order.append(f"enter-{tag}")
            await asyncio.sleep(0.01)
            order.append(f"exit-{tag}")

    await asyncio.gather(worker("a"), worker("b"))
    assert order in (
        ["enter-a", "exit-a", "enter-b", "exit-b"],
        ["enter-b", "exit-b", "enter-a", "exit-a"],
    )
    assert key not in conflict_locks
