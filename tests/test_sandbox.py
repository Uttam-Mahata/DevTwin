from __future__ import annotations

import subprocess

from devtwin.config import RepoSpec
from devtwin.execution.sandbox_pod import WORK, SandboxPodBridge
from devtwin.execution.worker_bridge import WorkerRequest
from devtwin.execution.worktree import WorktreeManager


class FakeKube:
    def __init__(self):
        self.namespace = "devtwin"
        self.created: list[tuple[str, dict]] = []
        self.deleted: list[tuple[str, str]] = []
        self.logs = ['{"type":"session","session_id":"s-1"}', "some stderr noise",
                     '{"type":"denied","tool":"Bash","reason":"no push"}',
                     '{"type":"result","subtype":"success","session_id":"s-1","result":"ok","total_cost_usd":0.1}']

    async def create(self, kind, body):
        self.created.append((kind, body))
        return body

    async def get(self, kind, name):
        return {"status": {"phase": "Succeeded"}}

    async def delete(self, kind, name):
        self.deleted.append((kind, name))

    async def follow_logs(self, pod, container):
        for line in self.logs:
            yield line


def bridge(kube):
    return SandboxPodBridge(image="devtwin:live", pvc="ws-pvc", workspace_root="/workspace",
                            token_file="", node_name="node-1", kube=kube)


async def test_sandbox_pod_is_gvisor_isolated_and_cleaned_up():
    kube = FakeKube()
    req = WorkerRequest(mode="engineer", prompt="fix", cwd="/workspace/devtwins/uttam/worktrees/azdo_wi_61",
                        mcp_servers={"ado": {"command": "npx", "env": {"PERSONAL_ACCESS_TOKEN": "x"}},
                                     "docs": {"command": "npx"}})
    res = await bridge(kube).run(req, correlation={"devtwin_id": "uttam", "thread_id": "t"})
    assert res.subtype == "success" and res.session_id == "s-1" and len(res.denials) == 1

    secret = next(b for k, b in kube.created if k == "secrets")
    pod = next(b for k, b in kube.created if k == "pods")
    spec = pod["spec"]
    assert spec["runtimeClassName"] == "gvisor" and spec["automountServiceAccountToken"] is False
    assert spec["nodeName"] == "node-1" and pod["metadata"]["labels"]["devtwin.io/role"] == "sandbox"
    c = spec["containers"][0]
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"] and spec["securityContext"]["runAsNonRoot"]
    mounts = {m["mountPath"]: m.get("subPath") for m in c["volumeMounts"]}
    assert mounts[WORK] == "workspace/devtwins/uttam/worktrees/azdo_wi_61"
    assert mounts["/home/devtwin/.claude"] == "workspace/devtwins/uttam/sandbox-claude"
    import json

    inner = json.loads(secret["stringData"]["request"])
    assert inner["cwd"] == WORK and inner["builtinSandbox"] is False
    assert list(inner["mcpServers"]) == ["docs"], "credentialed MCP servers must not enter the sandbox"
    assert ("pods", pod["metadata"]["name"]) in kube.deleted and ("secrets", secret["metadata"]["name"]) in kube.deleted


async def test_standalone_checkout_is_self_contained(tmp_path, remote):
    wm = WorktreeManager(tmp_path / "ws", "alice")
    repo = RepoSpec(name="svc", url=str(remote), base_ref="origin/main")
    wt = await wm.provision(repo, "alice.local_x_t1", standalone=True)
    assert (wt / ".git").is_dir(), "standalone checkout keeps its own .git (no worktree pointer)"
    branch = subprocess.run(["git", "-C", str(wt), "branch", "--show-current"], capture_output=True, text=True).stdout
    assert branch.strip() == "devtwin/local_x_t1"
    (wt / "app.py").write_text("def add(a, b):\n    return a + b\n")
    assert await wm.commit_all(wt, "fix add", "A", "a@x")
    assert "1 file changed" in await wm.diff_stat(wt, "origin/main")
    await wm.remove("alice.local_x_t1")
    assert not wt.exists()
