from __future__ import annotations

import json
import os
import subprocess

import httpx
import pytest

from devtwin import registry
from devtwin.config import Budgets, PluginRef, RepoSpec, Settings, Topology
from devtwin.execution.agent_sandbox import (
    AGENT_SANDBOX_GROUP,
    AGENT_SANDBOX_VERSION,
    SANDBOX_CLAIMS_PLURAL,
    AgentSandboxBridge,
)
from devtwin.execution.base import WorkerBackend
from devtwin.execution.k8s import Kube, _ServiceAccountAuth
from devtwin.execution.sandbox_pod import WORK, SandboxPodBridge, safe_thread_local
from devtwin.execution.worker_bridge import WorkerBridge, WorkerRequest
from devtwin.execution.worktree import MAX_UNTRACKED_FILE_BYTES, WorktreeManager
from devtwin.execution.worktree import _locks as wt_locks


class FakeKube:
    def __init__(self):
        self.namespace = "devtwin"
        self.created: list[tuple[str, dict]] = []
        self.deleted: list[tuple[str, str]] = []
        self.created_custom: list[tuple[str, str, str, dict]] = []
        self.deleted_custom: list[tuple[str, str, str, str]] = []
        self.pods_list: list[dict] = []
        self.secrets_list: list[dict] = []
        self.claims_list: list[dict] = []
        self.bound_pod_name: str = "warm-sandbox-pod-1"
        self.logs = [
            '{"type":"session","session_id":"s-1"}',
            "some stderr noise",
            '{"type":"denied","tool":"Bash","reason":"no push"}',
            '{"type":"result","subtype":"success","session_id":"s-1","result":"ok","total_cost_usd":0.1}',
        ]

    async def create(self, kind, body):
        self.created.append((kind, body))
        return body

    async def get(self, kind, name):
        return {"status": {"phase": "Succeeded"}}

    async def list(self, kind, label_selector=""):
        if kind == "pods":
            return list(self.pods_list)
        if kind == "secrets":
            return list(self.secrets_list)
        return []

    async def delete(self, kind, name):
        self.deleted.append((kind, name))

    async def create_custom(self, group, version, plural, body):
        self.created_custom.append((group, version, plural, body))
        return body

    async def get_custom(self, group, version, plural, name):
        return {
            "metadata": {"name": name},
            "status": {
                "sandbox": {"Name": self.bound_pod_name},
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }

    async def list_custom(self, group, version, plural, label_selector=""):
        return list(self.claims_list)

    async def delete_custom(self, group, version, plural, name):
        self.deleted_custom.append((group, version, plural, name))

    async def follow_logs(self, pod, container):
        for line in self.logs:
            yield line


def bridge(kube, **kwargs):
    return SandboxPodBridge(
        image="devtwin:live",
        pvc="ws-pvc",
        workspace_root="/workspace",
        token_file="",
        node_name="node-1",
        kube=kube,
        **kwargs,
    )


async def test_sandbox_pod_is_gvisor_isolated_and_cleaned_up():
    kube = FakeKube()
    req = WorkerRequest(
        mode="engineer",
        prompt="fix",
        cwd="/workspace/devtwins/uttam/worktrees/azdo_wi_61",
        mcp_servers={
            "ado": {"command": "npx", "env": {"PERSONAL_ACCESS_TOKEN": "x"}},
            "docs": {"command": "npx"},
        },
    )
    res = await bridge(kube).run(req, correlation={"devtwin_id": "uttam", "thread_id": "t"})
    assert res.subtype == "success" and res.session_id == "s-1" and len(res.denials) == 1

    secret = next(b for k, b in kube.created if k == "secrets")
    pod = next(b for k, b in kube.created if k == "pods")
    spec = pod["spec"]
    assert spec["runtimeClassName"] == "gvisor" and spec["automountServiceAccountToken"] is False
    assert spec["affinity"]["nodeAffinity"]["requiredDuringSchedulingIgnoredDuringExecution"]["nodeSelectorTerms"] == [
        {"matchFields": [{"key": "metadata.name", "operator": "In", "values": ["node-1"]}]}
    ]
    assert "nodeName" not in spec and pod["metadata"]["labels"]["devtwin.io/role"] == "sandbox"
    c = spec["containers"][0]
    assert c["securityContext"]["capabilities"]["drop"] == ["ALL"] and spec["securityContext"]["runAsNonRoot"]
    mounts = {m["mountPath"]: m.get("subPath") for m in c["volumeMounts"]}
    assert mounts[WORK] == "workspace/devtwins/uttam/worktrees/azdo_wi_61"
    assert mounts["/home/devtwin/.claude"] == "workspace/devtwins/uttam/sandbox-claude/t"

    inner = json.loads(secret["stringData"]["request"])
    assert inner["cwd"] == WORK and inner["builtinSandbox"] is False
    assert list(inner["mcpServers"]) == ["docs"], "credentialed MCP servers must not enter the sandbox"
    assert "claude_token" in secret["stringData"]
    assert ("pods", pod["metadata"]["name"]) in kube.deleted and ("secrets", secret["metadata"]["name"]) in kube.deleted


async def test_sandbox_claude_subpath_scoped_per_thread_and_sanitized():
    kube = FakeKube()
    sbx = bridge(kube)
    req1 = WorkerRequest(mode="engineer", prompt="a", cwd="/workspace/devtwins/uttam/worktrees/azdo_wi_1")
    req2 = WorkerRequest(mode="engineer", prompt="b", cwd="/workspace/devtwins/uttam/worktrees/azdo_wi_2")

    p1 = sbx.pod_spec("p1", "s1", req1, "uttam", thread_id="uttam.azdo_wi_1")
    p2 = sbx.pod_spec("p2", "s2", req2, "uttam", thread_id="uttam.azdo_wi_2")
    m1 = {m["mountPath"]: m.get("subPath") for m in p1["spec"]["containers"][0]["volumeMounts"]}
    m2 = {m["mountPath"]: m.get("subPath") for m in p2["spec"]["containers"][0]["volumeMounts"]}
    assert m1["/home/devtwin/.claude"] == "workspace/devtwins/uttam/sandbox-claude/azdo_wi_1"
    assert m2["/home/devtwin/.claude"] == "workspace/devtwins/uttam/sandbox-claude/azdo_wi_2"
    assert m1["/home/devtwin/.claude"] != m2["/home/devtwin/.claude"]

    # Path traversal characters are stripped/sanitized safely.
    assert ".." not in safe_thread_local("uttam.../../etc/passwd")
    assert "/" not in safe_thread_local("uttam.../../etc/passwd")


async def test_egress_proxy_omits_claude_token_and_injects_proxy_env(tmp_path):
    token_file = tmp_path / "claude.tok"
    token_file.write_text("dummy-test-token")
    kube = FakeKube()
    sbx = bridge(kube, egress_proxy_url="http://devtwin-egress-proxy:3128")
    req = WorkerRequest(mode="engineer", prompt="fix", cwd="/workspace/devtwins/uttam/worktrees/t1")

    res = await sbx.run(req, token_file=str(token_file), correlation={"devtwin_id": "uttam", "thread_id": "uttam.t1"})
    assert res.subtype == "success"

    secret = next(b for k, b in kube.created if k == "secrets")
    pod = next(b for k, b in kube.created if k == "pods")
    assert "claude_token" not in secret["stringData"]
    env_map = {e["name"]: e for e in pod["spec"]["containers"][0]["env"]}
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env_map
    assert env_map["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"]["value"] == "0"
    assert env_map["HTTP_PROXY"]["value"] == "http://devtwin-egress-proxy:3128"
    assert env_map["HTTPS_PROXY"]["value"] == "http://devtwin-egress-proxy:3128"
    assert env_map["NO_PROXY"]["value"] == "localhost,127.0.0.1"

    # Without an egress proxy, env scrub remains enabled to protect the injected OAuth token.
    direct_pod = bridge(kube).pod_spec("p-direct", "s-direct", req, "uttam", thread_id="uttam.t1")
    direct_env = {e["name"]: e for e in direct_pod["spec"]["containers"][0]["env"]}
    assert direct_env["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"]["value"] == "1"


async def test_sandbox_pod_sweep_orphans():
    kube = FakeKube()
    stale_pod = "devtwin-sbx-old"
    active_pod = "devtwin-sbx-live"
    kube.pods_list = [
        {"metadata": {"name": stale_pod}},
        {"metadata": {"name": active_pod}},
        {"metadata": {"name": "unrelated-pod"}},
    ]
    kube.secrets_list = [
        {"metadata": {"name": stale_pod}},
        {"metadata": {"name": active_pod}},
        {"metadata": {"name": "devtwin-other-secret"}},
    ]
    sbx = bridge(kube)
    deleted = await sbx.sweep_orphans(active_pods={active_pod})
    assert deleted == 2
    assert ("pods", stale_pod) in kube.deleted
    assert ("secrets", stale_pod) in kube.deleted
    assert ("pods", active_pod) not in kube.deleted
    assert ("pods", "unrelated-pod") not in kube.deleted


async def test_agent_sandbox_bridge_run_and_sweep():
    kube = FakeKube()
    sbx = AgentSandboxBridge(
        template_name="devtwin-gvisor",
        pvc="ws-pvc",
        workspace_root="/workspace",
        kube=kube,
        egress_proxy_url="http://egress:3128",
    )
    assert isinstance(sbx, WorkerBackend)
    req = WorkerRequest(mode="engineer", prompt="fix", cwd="/workspace/devtwins/uttam/worktrees/azdo_wi_9")
    res = await sbx.run(req, correlation={"devtwin_id": "uttam", "thread_id": "uttam.azdo_wi_9"})
    assert res.subtype == "success" and res.session_id == "s-1"

    assert len(kube.created_custom) == 1
    group, version, plural, claim = kube.created_custom[0]
    assert (group, version, plural) == (AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL)
    assert claim["kind"] == "SandboxClaim"
    assert claim["spec"]["sandboxTemplateRef"]["name"] == "devtwin-gvisor"
    assert claim["metadata"]["annotations"]["devtwin.io/claude-subpath"] == "workspace/devtwins/uttam/sandbox-claude/azdo_wi_9"
    assert claim["metadata"]["annotations"]["devtwin.io/egress-proxy"] == "http://egress:3128"

    secret = next(b for k, b in kube.created if k == "secrets")
    assert "claude_token" not in secret["stringData"]
    inner = json.loads(secret["stringData"]["request"])
    assert inner["env"]["CLAUDE_CODE_SUBPROCESS_ENV_SCRUB"] == "0"
    claim_name = claim["metadata"]["name"]
    assert (AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, claim_name) in kube.deleted_custom
    assert ("secrets", claim_name) in kube.deleted

    orphan_claim = "devtwin-sbx-orphan"
    keep_claim = "devtwin-sbx-keep"
    kube.claims_list = [
        {"metadata": {"name": orphan_claim}},
        {"metadata": {"name": keep_claim}},
    ]
    kube.secrets_list = [{"metadata": {"name": orphan_claim}}]
    swept = await sbx.sweep_orphans(active_pods={keep_claim})
    assert swept == 2
    assert (AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, orphan_claim) in kube.deleted_custom


async def test_kube_pooled_client_retries_and_rotates_token(tmp_path):
    token_path = tmp_path / "token"
    token_path.write_text("tok-v1")
    seen_auth: list[str] = []
    attempts = {"count": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        attempts["count"] += 1
        if attempts["count"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, text="rate limited")
        if attempts["count"] == 2:
            token_path.write_text("tok-v2")
            return httpx.Response(503, text="unavailable")
        if request.url.path.endswith("/pods"):
            return httpx.Response(200, json={"items": [{"metadata": {"name": "p1"}}]})
        return httpx.Response(200, json={"metadata": {"name": "claim-1"}})

    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(
        base_url="https://kube.local",
        transport=transport,
        auth=_ServiceAccountAuth(token_path),
    )
    kube = Kube("devtwin", http_client=client, max_retries=3, retry_base_delay=0.001, retry_max_delay=0.01)
    try:
        items = await kube.list("pods", label_selector="app=devtwin-sandbox")
        assert items == [{"metadata": {"name": "p1"}}]
        assert attempts["count"] == 3
        assert seen_auth == ["Bearer tok-v1", "Bearer tok-v1", "Bearer tok-v2"]

        cr = await kube.create_custom(AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, {"kind": "SandboxClaim"})
        assert cr["metadata"]["name"] == "claim-1"
    finally:
        await client.aclose()


def test_provider_factory_and_config_defaults():
    # New config defaults remain backwards-compatible.
    b = Budgets()
    assert b.daily_budget_usd == 20.0 and b.max_concurrent_sandboxes == 2
    s = Settings()
    assert s.sandbox_egress_proxy == "" and s.sandbox_template == "devtwin-gvisor"
    t = Topology()
    assert t.locks.provider == "auto" and t.telemetry.provider == "audit"

    # Entry points are discoverable through ProviderFactory and legacy helpers.
    sandboxes = registry.ProviderFactory.available("sandboxes")
    assert {"subprocess", "gvisor_pod", "agent_sandbox"}.issubset(set(sandboxes))
    assert {"memory", "postgres"}.issubset(set(registry.ProviderFactory.available("locks")))
    assert {"audit", "otel"}.issubset(set(registry.ProviderFactory.available("telemetry")))

    # Direct create & create_from_ref with from_settings().
    wb = registry.ProviderFactory.create("sandboxes", "subprocess", "node worker/src/index.mjs")
    assert isinstance(wb, WorkerBridge) and isinstance(wb, WorkerBackend)

    ref = PluginRef(provider="subprocess", settings={"worker_cmd": "echo hello"})
    wb2 = registry.ProviderFactory.create_from_ref("sandboxes", ref, s)
    assert isinstance(wb2, WorkerBridge) and wb2.cmd == ["echo", "hello"]

    # Regular provider without from_settings receives ref.settings positionally.
    emb = registry.ProviderFactory.create_from_ref("embedders", PluginRef(provider="hashing", settings={"dims": 32}))
    assert emb.dims == 32

    # Unknown provider error uses clean singular kind name.
    with pytest.raises(LookupError, match="no sandbox provider named"):
        registry.resolve("sandboxes", "nonexistent")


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
    # Bare lock entry is evicted after ensure_bare completes.
    assert str(wm.bare(repo)) not in wt_locks
    await wm.remove("alice.local_x_t1")
    assert not wt.exists()


async def test_worktree_gc_protects_threads_and_cleans_claude_dir(tmp_path, remote):
    wm = WorktreeManager(tmp_path / "ws", "alice")
    repo = RepoSpec(name="svc", url=str(remote), base_ref="origin/main")
    wt_keep = await wm.provision(repo, "alice.keep_t1", standalone=True)
    wt_drop = await wm.provision(repo, "alice.drop_t2", standalone=True)

    claude_keep = wm.claude_dir / "keep_t1"
    claude_drop = wm.claude_dir / "drop_t2"
    claude_keep.mkdir(parents=True)
    claude_drop.mkdir(parents=True)
    (claude_keep / "session.json").write_text("{}")
    (claude_drop / "session.json").write_text("{}")

    # Backdate both worktrees so both look idle.
    old = 1_000_000.0
    os.utime(wt_keep, (old, old))
    os.utime(wt_drop, (old, old))

    removed = await wm.gc(max_idle_s=10, protected_threads={"alice.keep_t1"})
    assert removed == ["drop_t2"]
    assert wt_keep.exists() and claude_keep.exists()
    assert not wt_drop.exists() and not claude_drop.exists()


async def test_commit_all_skips_oversized_and_blocked_untracked_artifacts(tmp_path, remote):
    wm = WorktreeManager(tmp_path / "ws", "alice")
    repo = RepoSpec(name="svc", url=str(remote), base_ref="origin/main")
    wt = await wm.provision(repo, "alice.t_art", standalone=True)

    (wt / "good.py").write_text("x = 1\n")
    (wt / "node_modules" / "pkg").mkdir(parents=True)
    (wt / "node_modules" / "pkg" / "index.js").write_text("module.exports = 1;\n")
    (wt / "huge.bin").write_bytes(b"0" * (MAX_UNTRACKED_FILE_BYTES + 10))

    assert await wm.commit_all(wt, "add good", "A", "a@x")
    committed = subprocess.check_output(
        ["git", "-C", str(wt), "show", "--name-only", "--pretty=format:", "HEAD"], text=True
    ).splitlines()
    assert "good.py" in committed
    assert "huge.bin" not in committed
    assert not any("node_modules" in f for f in committed)


async def test_worktree_provision_reuse_and_drop_sandbox_artifacts_handle_gitignored(tmp_path, remote):
    wm = WorktreeManager(tmp_path / "ws", "alice")
    repo = RepoSpec(name="svc", url=str(remote), base_ref="origin/main")
    wt = await wm.provision(repo, "alice.t_bwrap", standalone=True)

    # Track a 0-byte .npmrc and gitignore .env + package.json to verify both tracked and ignored handling.
    (wt / ".gitignore").write_text(".env\npackage.json\n")
    (wt / ".npmrc").write_text("")
    subprocess.run(["git", "-C", str(wt), "add", ".gitignore", ".npmrc"], check=True)
    subprocess.run(
        ["git", "-C", str(wt), "-c", "user.name=A", "-c", "user.email=a@x", "commit", "-m", "track npmrc and gitignore"],
        check=True,
    )

    # Simulate stale 0-byte placeholders (including gitignored .env and package.json) plus non-empty placeholder.
    (wt / "package.json").write_text("")
    (wt / ".env").write_text("")
    (wt / ".env.local").write_text("KEEP=1\n")

    # Re-provisioning an existing worktree must clean stale 0-byte placeholders before the next run.
    reused = await wm.provision(repo, "alice.t_bwrap", standalone=True)
    assert reused == wt
    assert not (wt / "package.json").exists()
    assert not (wt / ".env").exists()
    assert (wt / ".npmrc").exists(), "tracked 0-byte file must never be removed"
    assert (wt / ".env.local").read_text() == "KEEP=1\n", "non-empty placeholder must never be removed"

    # Direct drop_sandbox_artifacts call also removes gitignored 0-byte files and returns them.
    (wt / ".env").write_text("")
    (wt / "package.json").write_text("")
    dropped = await wm.drop_sandbox_artifacts(wt)
    assert set(dropped) == {".env", "package.json"}
    assert (wt / ".npmrc").exists()

    # A root package.json stub left by a crashed worker is removed; a real untracked one is kept.
    from devtwin.execution.worktree import ROOT_PACKAGE_STUB
    (wt / "package.json").write_text(ROOT_PACKAGE_STUB)
    assert "package.json" in await wm.drop_sandbox_artifacts(wt)
    assert not (wt / "package.json").exists()
    (wt / "package.json").write_text('{"name": "real"}\n')
    assert "package.json" not in await wm.drop_sandbox_artifacts(wt)
    assert (wt / "package.json").exists()


def test_root_package_stub_matches_worker():
    import json
    import re
    from pathlib import Path

    from devtwin.execution.worktree import ROOT_PACKAGE_STUB

    src = (Path(__file__).resolve().parents[1] / "worker" / "src" / "index.mjs").read_text()
    m = re.search(r"export const ROOT_PACKAGE_STUB = '(.*)';", src)
    assert m, "ROOT_PACKAGE_STUB not found in worker/src/index.mjs"
    assert m.group(1).replace("\\n", "\n") == ROOT_PACKAGE_STUB
    assert json.loads(ROOT_PACKAGE_STUB)["private"] is True
