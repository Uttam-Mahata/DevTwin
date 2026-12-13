from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from devtwin import registry
from devtwin.config import Settings, Topology
from devtwin.execution.worker_bridge import WorkerResult
from devtwin.graph.builder import build_graph
from devtwin.runtime.services import open_services
from devtwin.runtime.supervisor import Supervisor

OWNER = "owner@example.com"
MATE = "mate@example.com"


def topology(tmp: Path, phase: int = 1, **gov) -> Topology:
    return Topology.model_validate({
        "teams": [{"id": "platform", "shared_episodic": True}],
        "devtwins": [{
            "id": "alice", "owner_email": OWNER, "display_name": "Alice", "team": "platform",
            "command_channel": "local", "self_dm_target": "local/self",
            "channels": [{"provider": "local", "settings": {"outbox": str(tmp / "outbox.jsonl")}}],
            "codehosts": [{"provider": "local", "settings": {"outbox": str(tmp / "outbox.jsonl")}}],
            "repos": [{"name": "svc", "url": str(tmp / "remote.git"), "base_ref": "origin/main", "codehost": "local"}],
            "governance": {"rollout_phase": phase, "known_teammates": [MATE], **gov},
            "retrieval": {"semantic_min_score": 0.2, "episodic_min_score": 0.1},
        }, {
            "id": "bob", "owner_email": "bob@example.com", "team": "platform",
            "command_channel": "local", "self_dm_target": "local/self",
            "channels": [{"provider": "local"}],
        }],
        "llm": {"provider": "heuristic"},
        "embedder": {"provider": "hashing", "settings": {"dims": 256}},
    })


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    src = tmp_path / "src"
    src.mkdir()
    run = lambda *a, cwd=src: subprocess.run(a, cwd=cwd, check=True, capture_output=True)  # noqa: E731
    run("git", "init", "-q", "-b", "main")
    (src / "app.py").write_text("def add(a, b):\n    return a - b\n")
    run("git", "add", ".")
    run("git", "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-qm", "init")
    run("git", "clone", "-q", "--bare", str(src), str(tmp_path / "remote.git"), cwd=tmp_path)
    return tmp_path / "remote.git"


class FakeBridge:
    """Stands in for the Node worker: edits the worktree and returns structured output."""

    def __init__(self):
        self.calls = []

    async def run(self, req, *, token_file="", correlation=None, on_session=None):
        self.calls.append(req)
        if on_session:
            on_session("sess-1")
        Path(req.cwd, "app.py").write_text("def add(a, b):\n    return a + b\n")
        for name in (".env", "package.json", ".npmrc"):  # what Claude Code's bwrap sandbox leaves behind
            Path(req.cwd, name).touch()
        return WorkerResult(
            subtype="success", is_error=False, session_id="sess-1", result="done", total_cost_usd=0.12,
            num_turns=4, denials=[], structured_output={
                "draft_reply": "Fixed the sign bug in add().", "risk_level": "medium",
                "commit_message": "fix add sign", "episode": {"problem": "add subtracts", "root_cause": "typo",
                                                               "resolution": "use +"},
                "proposed_actions": [{"kind": "create_pr", "title": "Fix add", "body": "sign bug"}],
            })


@pytest.fixture
async def harness(tmp_path, remote, request):
    phase = getattr(request, "param", 1)
    settings = Settings(workspace=tmp_path / "ws", database_url="", _env_file=None)
    topo = topology(tmp_path, phase=phase)
    async with open_services(settings, topo) as svc:
        svc.bridge = FakeBridge()
        graph = build_graph(svc)
        yield svc, graph, Supervisor(svc, graph), tmp_path


__all__ = ["registry", "OWNER", "MATE"]
