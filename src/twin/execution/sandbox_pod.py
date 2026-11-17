"""gVisor sandbox backend: every worker run is a short-lived Pod with ``runtimeClassName: gvisor``.

Why: with the subprocess backend a prompt-injected agent shares a kernel, filesystem and network with
the orchestrator (Postgres creds, every twin's PATs, the service-account token). In a sandbox Pod it has:

* a user-space kernel (gVisor ``runsc``) between it and the host;
* only *this task's* checkout mounted (a PVC sub-path), plus a per-twin ``~/.claude`` for session resume;
* no service-account token, no capabilities, non-root, seccomp RuntimeDefault;
* a NetworkPolicy (label ``twin.io/role=sandbox``) that blocks cluster/private/metadata addresses, so it
  cannot reach Postgres, the orchestrator API or cloud metadata, only the public internet on 443/80;
* exactly one credential: the twin's Claude token (in a per-run Secret, deleted afterwards).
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
from typing import Any

from twin.audit import audit
from twin.execution.k8s import Kube, KubeError
from twin.execution.worker_bridge import WorkerRequest, WorkerResult, _Collector, _corr, read_token

WORK = "/work"


class SandboxPodBridge:
    name = "gvisor_pod"

    def __init__(self, *, image: str, pvc: str, workspace_root: str = "/workspace",
                 pvc_subpath_prefix: str = "workspace", runtime_class: str = "gvisor",
                 token_file: str = "", namespace: str | None = None, cpu: str = "1", memory: str = "3Gi",
                 node_name: str | None = None, kube: Kube | None = None,
                 deny_probes: str = "twin-postgres:5432,twin-orchestrator:80,169.254.169.254:80"):
        self.image, self.pvc, self.runtime_class = image, pvc, runtime_class
        self.workspace_root = workspace_root.rstrip("/")
        self.prefix = pvc_subpath_prefix.strip("/")
        self.token_file, self.cpu, self.memory, self.node_name = token_file, cpu, memory, node_name
        self.kube = kube or Kube(namespace)
        self.deny_probes = deny_probes

    def _subpath(self, path: str) -> str:
        if not path.startswith(self.workspace_root + "/"):
            raise ValueError(f"{path} is outside the shared workspace {self.workspace_root}")
        rel = path[len(self.workspace_root) + 1:]
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def pod_spec(self, name: str, secret: str, req: WorkerRequest, twin_id: str) -> dict[str, Any]:
        labels = {"app": "twin-sandbox", "twin.io/role": "sandbox", "twin.io/twin": twin_id}
        boot = ("mkdir -p ~/.claude && { [ -f ~/.claude/CLAUDE.md ] || cp /app/CLAUDE.md ~/.claude/CLAUDE.md; }"
                " && exec node /app/worker/src/index.mjs")
        spec: dict[str, Any] = {
            "runtimeClassName": self.runtime_class,
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "activeDeadlineSeconds": int(req.timeout_ms / 1000) + 120,
            "securityContext": {"runAsUser": 10001, "runAsGroup": 10001, "fsGroup": 10001,
                                "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
            "containers": [{
                "name": "worker", "image": self.image, "imagePullPolicy": "IfNotPresent",
                "command": ["/bin/sh", "-c", boot], "workingDir": WORK,
                "env": [
                    {"name": "HOME", "value": "/home/twin"},
                    {"name": "TWIN_REQUEST_FILE", "value": "/run/twin/request.json"},
                    {"name": "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB", "value": "1"},
                    {"name": "TWIN_EGRESS_DENY_PROBES", "value": self.deny_probes},
                    {"name": "CLAUDE_CODE_OAUTH_TOKEN",
                     "valueFrom": {"secretKeyRef": {"name": secret, "key": "claude_token"}}},
                ],
                "resources": {"requests": {"cpu": "500m", "memory": "1Gi"},
                              "limits": {"cpu": self.cpu, "memory": self.memory}},
                "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                "volumeMounts": [
                    {"name": "ws", "mountPath": WORK, "subPath": self._subpath(req.cwd or "")},
                    {"name": "ws", "mountPath": "/home/twin/.claude",
                     "subPath": f"{self.prefix}/twins/{twin_id}/sandbox-claude".lstrip("/")},
                    {"name": "req", "mountPath": "/run/twin", "readOnly": True},
                    {"name": "tmp", "mountPath": "/tmp"},
                ],
            }],
            "volumes": [
                {"name": "ws", "persistentVolumeClaim": {"claimName": self.pvc}},
                {"name": "req", "secret": {"secretName": secret, "items": [{"key": "request", "path": "request.json"}]}},
                {"name": "tmp", "emptyDir": {"sizeLimit": "2Gi"}},
            ],
        }
        if self.node_name:  # RWO workspace: co-locate with the orchestrator
            spec["nodeName"] = self.node_name
        return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "labels": labels}, "spec": spec}

    async def _wait_started(self, name: str, timeout: float = 180) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            pod = await self.kube.get("pods", name)
            phase = (pod or {}).get("status", {}).get("phase")
            if phase in ("Running", "Succeeded", "Failed"):
                return
            for cs in (pod or {}).get("status", {}).get("containerStatuses", []) or []:
                reason = ((cs.get("state") or {}).get("waiting") or {}).get("reason", "")
                if reason in ("ErrImagePull", "ImagePullBackOff", "CreateContainerConfigError",
                              "CreateContainerError", "RunContainerError"):
                    raise KubeError(f"sandbox pod {name} failed to start: {reason}")
            await asyncio.sleep(1)
        raise KubeError(f"sandbox pod {name} did not start within {timeout:.0f}s")

    async def run(self, req: WorkerRequest, *, token_file: str = "", correlation: dict[str, Any] | None = None,
                  on_session: Callable[[str], None] | None = None) -> WorkerResult:
        corr = _corr(correlation)
        col = _Collector(req, corr, on_session)
        twin_id = str(corr.get("twin_id") or "twin")
        name = f"twin-sbx-{re.sub(r'[^a-z0-9-]', '-', twin_id.lower())[:20]}-{uuid.uuid4().hex[:8]}"
        # Inside the sandbox the checkout is always at /work; code-host credentials never go in.
        inner = WorkerRequest(**{**req.__dict__, "cwd": WORK, "builtin_sandbox": False,
                                 "mcp_servers": {k: v for k, v in req.mcp_servers.items() if not v.get("env")},
                                 "env": {}})
        if dropped := sorted(set(req.mcp_servers) - set(inner.mcp_servers)):
            audit("sandbox.mcp_dropped", servers=dropped, reason="credentialed MCP servers stay outside", **corr)
        token = read_token(token_file or self.token_file)
        secret = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                  "metadata": {"name": name, "labels": {"app": "twin-sandbox"}},
                  "stringData": {"claude_token": token, "request": json.dumps(inner.to_json())}}
        await self.kube.create("secrets", secret)
        try:
            await self.kube.create("pods", self.pod_spec(name, name, req, twin_id))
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
            await self.kube.delete("pods", name)
            await self.kube.delete("secrets", name)
        return col.result(backend=self.name)
