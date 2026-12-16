"""gVisor sandbox backend: every worker run is a short-lived Pod with ``runtimeClassName: gvisor``.

Why: with the subprocess backend a prompt-injected agent shares a kernel, filesystem and network with
the orchestrator (Postgres creds, every devtwin's PATs, the service-account token). In a sandbox Pod it has:

* a user-space kernel (gVisor ``runsc``) between it and the host;
* only *this task's* checkout mounted (a PVC sub-path), plus a per-thread ``~/.claude`` for session resume;
* no service-account token, no capabilities, non-root, seccomp RuntimeDefault;
* a NetworkPolicy (label ``devtwin.io/role=sandbox``) that blocks cluster/private/metadata addresses, so it
  cannot reach Postgres, the orchestrator API or cloud metadata, only the public internet on 443/80 (or an
  optional L7 egress proxy);
* when ``egress_proxy_url`` is configured, zero credentials enter the sandbox (the proxy injects Anthropic auth);
  otherwise only the devtwin's Claude token enters via a per-run Secret deleted afterwards.
  Code-host credentials never enter the sandbox — MCP servers that need a PAT are dropped here, and
  pushes/PRs still happen in the orchestrator after HITL approval.

The checkout must be self-contained (``WorktreeManager.provision(..., standalone=True)``) because a git
worktree's metadata lives in the bare repo, which is deliberately not mounted.

Requires the gVisor RuntimeClass + RBAC + NetworkPolicy in ``deploy/k8s/components/gvisor-sandbox``. The
shared RWO workspace PVC means sandbox pods must land on the orchestrator's node (single-node, or use
an RWX volume / pod affinity on multi-node clusters).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from devtwin.audit import audit
from devtwin.domain import split_thread_key
from devtwin.execution.base import WorkerBackend
from devtwin.execution.k8s import Kube, KubeError
from devtwin.execution.worker_bridge import WorkerRequest, WorkerResult, _Collector, _corr, read_token

if TYPE_CHECKING:
    from devtwin.config import Settings

WORK = "/work"
SANDBOX_PREFIX = "devtwin-sbx-"
SANDBOX_LABEL_SELECTOR = "app=devtwin-sandbox"


def safe_thread_local(thread_id: str | None) -> str:
    """Derive a path-traversal-safe per-thread directory name from a thread_id."""
    if not thread_id:
        return "default"
    _, local = split_thread_key(str(thread_id))
    raw = local or str(thread_id)
    cleaned = re.sub(r"[^A-Za-z0-9_-]", "_", raw).strip("_")
    return cleaned[:128] or "default"


class SandboxPodBridge(WorkerBackend):
    name = "gvisor_pod"

    def __init__(
        self,
        *,
        image: str,
        pvc: str,
        workspace_root: str = "/workspace",
        pvc_subpath_prefix: str = "workspace",
        runtime_class: str = "gvisor",
        token_file: str = "",
        namespace: str | None = None,
        cpu: str = "1",
        memory: str = "3Gi",
        node_name: str | None = None,
        kube: Kube | None = None,
        deny_probes: str = "devtwin-postgres:5432,devtwin-orchestrator:80,169.254.169.254:80",
        egress_proxy_url: str = "",
    ):
        self.image, self.pvc, self.runtime_class = image, pvc, runtime_class
        self.workspace_root = workspace_root.rstrip("/")
        self.prefix = pvc_subpath_prefix.strip("/")
        self.token_file, self.cpu, self.memory, self.node_name = token_file, cpu, memory, node_name
        self.kube = kube or Kube(namespace)
        self.deny_probes = deny_probes
        self.egress_proxy_url = egress_proxy_url.strip()
        self._active_pods: set[str] = set()

    @classmethod
    def from_settings(cls, settings: Settings, options: dict[str, Any] | None = None) -> SandboxPodBridge:
        opts = options or {}
        return cls(
            image=opts.get("image", settings.sandbox_image),
            pvc=opts.get("pvc", settings.sandbox_pvc),
            workspace_root=opts.get("workspace_root", str(settings.workspace)),
            pvc_subpath_prefix=opts.get("pvc_subpath_prefix", "workspace"),
            runtime_class=opts.get("runtime_class", settings.sandbox_runtime_class),
            token_file=opts.get("token_file", settings.claude_token_file),
            namespace=opts.get("namespace"),
            cpu=opts.get("cpu", settings.sandbox_cpu),
            memory=opts.get("memory", settings.sandbox_memory),
            node_name=opts.get("node_name", settings.sandbox_node_name or None),
            deny_probes=opts.get(
                "deny_probes", "devtwin-postgres:5432,devtwin-orchestrator:80,169.254.169.254:80"
            ),
            egress_proxy_url=opts.get("egress_proxy_url", settings.sandbox_egress_proxy),
        )

    def _subpath(self, path: str) -> str:
        if not path.startswith(self.workspace_root + "/"):
            raise ValueError(f"{path} is outside the shared workspace {self.workspace_root}")
        rel = path[len(self.workspace_root) + 1 :]
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def _claude_subpath(self, devtwin_id: str, thread_id: str | None) -> str:
        thread_local = safe_thread_local(thread_id)
        return f"{self.prefix}/devtwins/{devtwin_id}/sandbox-claude/{thread_local}".lstrip("/")

    def pod_spec(
        self,
        name: str,
        secret: str,
        req: WorkerRequest,
        devtwin_id: str,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        labels = {"app": "devtwin-sandbox", "devtwin.io/role": "sandbox", "devtwin.io/devtwin": devtwin_id}
        env: list[dict[str, Any]] = [
            {"name": "HOME", "value": "/home/devtwin"},
            {"name": "DEVTWIN_REQUEST_FILE", "value": "/run/devtwin/request.json"},
            {"name": "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "value": "0" if self.egress_proxy_url else "1"},
            {"name": "DEVTWIN_EGRESS_DENY_PROBES", "value": self.deny_probes},
        ]
        if self.egress_proxy_url:
            # L7 egress proxy injects Anthropic auth; keep credentials completely out of the sandbox.
            env.extend([
                {"name": "HTTP_PROXY", "value": self.egress_proxy_url},
                {"name": "HTTPS_PROXY", "value": self.egress_proxy_url},
                {"name": "NO_PROXY", "value": "localhost,127.0.0.1"},
            ])
        else:
            env.append({
                "name": "CLAUDE_CODE_OAUTH_TOKEN",
                "valueFrom": {"secretKeyRef": {"name": secret, "key": "claude_token"}},
            })

        spec: dict[str, Any] = {
            "runtimeClassName": self.runtime_class,
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "activeDeadlineSeconds": int(req.timeout_ms / 1000) + 120,
            "securityContext": {
                "runAsUser": 10001,
                "runAsGroup": 10001,
                "fsGroup": 10001,
                "runAsNonRoot": True,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "containers": [{
                "name": "worker",
                "image": self.image,
                "imagePullPolicy": "IfNotPresent",
                "command": ["node", "/app/worker/src/index.mjs"],
                "workingDir": WORK,
                "env": env,
                "resources": {
                    "requests": {"cpu": "500m", "memory": "1Gi"},
                    "limits": {"cpu": self.cpu, "memory": self.memory},
                },
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [
                    {"name": "ws", "mountPath": WORK, "subPath": self._subpath(req.cwd or "")},
                    {
                        "name": "ws",
                        "mountPath": "/home/devtwin/.claude",
                        "subPath": self._claude_subpath(devtwin_id, thread_id),
                    },
                    {"name": "req", "mountPath": "/run/devtwin", "readOnly": True},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            }],
            "volumes": [
                {"name": "ws", "persistentVolumeClaim": {"claimName": self.pvc}},
                {
                    "name": "req",
                    "secret": {
                        "secretName": secret,
                        "items": [{"key": "request", "path": "request.json"}],
                    },
                },
                {"name": "tmp", "emptyDir": {"sizeLimit": "2Gi"}},
            ],
        }
        if self.node_name:  # RWO workspace: co-locate with the orchestrator
            # Affinity, not spec.nodeName: nodeName bypasses the scheduler, so a full node fails the pod at
            # once (OutOfcpu) instead of leaving it Pending until a running sandbox frees its share.
            term = {"matchFields": [{"key": "metadata.name", "operator": "In", "values": [self.node_name]}]}
            spec["affinity"] = {
                "nodeAffinity": {
                    "requiredDuringSchedulingIgnoredDuringExecution": {"nodeSelectorTerms": [term]}
                }
            }
        return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": labels}, "spec": spec}

    async def _wait_started(self, name: str, timeout: float = 600) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            pod = await self.kube.get("pods", name)
            phase = (pod or {}).get("status", {}).get("phase")
            if phase in ("Running", "Succeeded", "Failed"):
                return
            for cs in (pod or {}).get("status", {}).get("containerStatuses", []) or []:
                reason = ((cs.get("state") or {}).get("waiting") or {}).get("reason", "")
                if reason in (
                    "ErrImagePull",
                    "ImagePullBackOff",
                    "CreateContainerConfigError",
                    "CreateContainerError",
                    "RunContainerError",
                ):
                    raise KubeError(f"sandbox pod {name} failed to start: {reason}")
            await asyncio.sleep(1)
        raise KubeError(f"sandbox pod {name} did not start within {timeout:.0f}s")

    async def run(
        self,
        req: WorkerRequest,
        *,
        token_file: str = "",
        correlation: dict[str, Any] | None = None,
        on_session: Callable[[str], None] | None = None,
    ) -> WorkerResult:
        corr = _corr(correlation)
        col = _Collector(req, corr, on_session)
        devtwin_id = str(corr.get("devtwin_id") or "devtwin")
        thread_id = corr.get("thread_id")
        name = f"{SANDBOX_PREFIX}{re.sub(r'[^a-z0-9-]', '-', devtwin_id.lower())[:20]}-{uuid.uuid4().hex[:8]}"
        # Inside the sandbox the checkout is always at /work; code-host credentials never go in.
        inner = WorkerRequest(
            **{
                **req.__dict__,
                "cwd": WORK,
                "builtin_sandbox": False,
                "mcp_servers": {k: v for k, v in req.mcp_servers.items() if not v.get("env")},
                "env": {},
            }
        )
        if dropped := sorted(set(req.mcp_servers) - set(inner.mcp_servers)):
            audit("sandbox.mcp_dropped", servers=dropped, reason="credentialed MCP servers stay outside", **corr)

        string_data: dict[str, str] = {"request": json.dumps(inner.to_json())}
        if not self.egress_proxy_url:
            string_data["claude_token"] = read_token(token_file or self.token_file)

        secret = {
            "apiVersion": "v1",
            "kind": "Secret",
            "type": "Opaque",
            "metadata": {"name": name, "labels": {"app": "devtwin-sandbox"}},
            "stringData": string_data,
        }
        self._active_pods.add(name)
        await self.kube.create("secrets", secret)
        try:
            await self.kube.create("pods", self.pod_spec(name, name, req, devtwin_id, thread_id=thread_id))
            audit("sandbox.started", pod=name, runtime_class=self.runtime_class, **corr)
            await self._wait_started(name)

            async def pump() -> None:
                async for line in self.kube.follow_logs(name, "worker"):
                    col.feed(line)

            try:
                await asyncio.wait_for(pump(), timeout=req.timeout_ms / 1000 + 60)
            except TimeoutError:
                col.final = {"subtype": "error_timeout", "is_error": True, "result": "sandbox wall-clock timeout"}
            pod = await self.kube.get("pods", name) or {}
            audit("sandbox.finished", pod=name, phase=pod.get("status", {}).get("phase"), **corr)
        except KubeError as e:
            audit("sandbox.error", pod=name, error=str(e), **corr)
            col.final = col.final or {"subtype": "error_sandbox", "is_error": True, "result": str(e)}
        finally:
            try:
                await self.kube.delete("pods", name)
            finally:
                try:
                    await self.kube.delete("secrets", name)
                finally:
                    self._active_pods.discard(name)
        return col.result(backend=self.name)

    async def sweep_orphans(self, active_pods: set[str] | None = None) -> int:
        """Delete stale devtwin-sbx-* pods and secrets left behind after orchestrator crashes."""
        protected = set(self._active_pods) | set(active_pods or ())
        deleted = 0

        pods = await self.kube.list("pods", label_selector=SANDBOX_LABEL_SELECTOR)
        for pod in pods:
            name = str((pod.get("metadata") or {}).get("name") or "")
            if not name.startswith(SANDBOX_PREFIX) or name in protected:
                continue
            await self.kube.delete("pods", name)
            audit("sandbox.orphan_swept", kind="pod", name=name)
            deleted += 1

        secrets = await self.kube.list("secrets", label_selector=SANDBOX_LABEL_SELECTOR)
        for sec in secrets:
            name = str((sec.get("metadata") or {}).get("name") or "")
            if not name.startswith(SANDBOX_PREFIX) or name in protected:
                continue
            await self.kube.delete("secrets", name)
            audit("sandbox.orphan_swept", kind="secret", name=name)
            deleted += 1

        return deleted
