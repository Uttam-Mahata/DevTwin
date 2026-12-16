"""kubernetes-sigs/agent-sandbox backend (``agents.x-k8s.io/v1beta1`` ``SandboxClaim``).

Claims a pre-warmed sandbox from a ``SandboxTemplate`` / ``SandboxWarmPool`` for fast sub-second
cold starts while retaining gVisor kernel isolation, per-thread ``~/.claude`` state, optional
L7 egress proxy credential isolation, and automatic cleanup on completion or crash recovery.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from devtwin.audit import audit
from devtwin.execution.base import WorkerBackend
from devtwin.execution.k8s import Kube, KubeError
from devtwin.execution.sandbox_pod import (
    SANDBOX_LABEL_SELECTOR,
    SANDBOX_PREFIX,
    WORK,
    safe_thread_local,
)
from devtwin.execution.worker_bridge import WorkerRequest, WorkerResult, _Collector, _corr, read_token

if TYPE_CHECKING:
    from devtwin.config import Settings

AGENT_SANDBOX_GROUP = "agents.x-k8s.io"
AGENT_SANDBOX_VERSION = "v1beta1"
SANDBOX_CLAIMS_PLURAL = "sandboxclaims"


class AgentSandboxBridge(WorkerBackend):
    """WorkerBackend backed by ``kubernetes-sigs/agent-sandbox`` SandboxClaim CRDs."""

    name = "agent_sandbox"

    def __init__(
        self,
        *,
        template_name: str = "devtwin-gvisor",
        pvc: str = "",
        workspace_root: str = "/workspace",
        pvc_subpath_prefix: str = "workspace",
        token_file: str = "",
        namespace: str | None = None,
        kube: Kube | None = None,
        egress_proxy_url: str = "",
        container_name: str = "worker",
    ):
        self.template_name = template_name
        self.pvc = pvc
        self.workspace_root = workspace_root.rstrip("/")
        self.prefix = pvc_subpath_prefix.strip("/")
        self.token_file = token_file
        self.kube = kube or Kube(namespace)
        self.egress_proxy_url = egress_proxy_url.strip()
        self.container_name = container_name
        self._active_claims: set[str] = set()

    @classmethod
    def from_settings(cls, settings: Settings, options: dict[str, Any] | None = None) -> AgentSandboxBridge:
        opts = options or {}
        return cls(
            template_name=opts.get("template_name", settings.sandbox_template),
            pvc=opts.get("pvc", settings.sandbox_pvc),
            workspace_root=opts.get("workspace_root", str(settings.workspace)),
            pvc_subpath_prefix=opts.get("pvc_subpath_prefix", "workspace"),
            token_file=opts.get("token_file", settings.claude_token_file),
            namespace=opts.get("namespace"),
            egress_proxy_url=opts.get("egress_proxy_url", settings.sandbox_egress_proxy),
            container_name=opts.get("container_name", "worker"),
        )

    def _subpath(self, path: str) -> str:
        if not path.startswith(self.workspace_root + "/"):
            raise ValueError(f"{path} is outside the shared workspace {self.workspace_root}")
        rel = path[len(self.workspace_root) + 1 :]
        return f"{self.prefix}/{rel}" if self.prefix else rel

    def _claude_subpath(self, devtwin_id: str, thread_id: str | None) -> str:
        thread_local = safe_thread_local(thread_id)
        return f"{self.prefix}/devtwins/{devtwin_id}/sandbox-claude/{thread_local}".lstrip("/")

    def claim_spec(
        self,
        name: str,
        secret: str,
        req: WorkerRequest,
        devtwin_id: str,
        thread_id: str | None = None,
    ) -> dict[str, Any]:
        labels = {
            "app": "devtwin-sandbox",
            "devtwin.io/role": "sandbox",
            "devtwin.io/devtwin": devtwin_id,
            "devtwin.io/backend": self.name,
        }
        annotations = {
            "devtwin.io/request-secret": secret,
            "devtwin.io/work-subpath": self._subpath(req.cwd or ""),
            "devtwin.io/claude-subpath": self._claude_subpath(devtwin_id, thread_id),
        }
        if self.egress_proxy_url:
            annotations["devtwin.io/egress-proxy"] = self.egress_proxy_url

        spec: dict[str, Any] = {
            "sandboxTemplateRef": {"name": self.template_name},
            "lifecycle": {
                "shutdownPolicy": "Delete",
                "shutdownTime": None,
            },
        }
        return {
            "apiVersion": f"{AGENT_SANDBOX_GROUP}/{AGENT_SANDBOX_VERSION}",
            "kind": "SandboxClaim",
            "metadata": {"name": name, "labels": labels, "annotations": annotations},
            "spec": spec,
        }

    async def _wait_bound(self, name: str, timeout: float = 120) -> str:
        """Wait for the SandboxClaim controller to bind a Sandbox pod and return its pod name."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            claim = await self.kube.get_custom(AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, name)
            status = (claim or {}).get("status") or {}
            sandbox_ref = status.get("sandbox") or {}
            pod_name = sandbox_ref.get("Name") or sandbox_ref.get("name") or status.get("podName") or ""
            conditions = status.get("conditions") or []
            for cond in conditions:
                if cond.get("type") == "Ready" and cond.get("status") == "False":
                    reason = cond.get("reason", "")
                    if reason in ("TemplateNotFound", "InvalidTemplate", "Failed"):
                        raise KubeError(f"SandboxClaim {name} failed: {reason} {cond.get('message', '')}")
            if pod_name:
                return str(pod_name)
            await asyncio.sleep(0.5)
        raise KubeError(f"SandboxClaim {name} did not bind within {timeout:.0f}s")

    async def _wait_pod_started(self, pod_name: str, timeout: float = 300) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while loop.time() < end:
            pod = await self.kube.get("pods", pod_name)
            phase = (pod or {}).get("status", {}).get("phase")
            if phase in ("Running", "Succeeded", "Failed"):
                return
            await asyncio.sleep(0.5)
        raise KubeError(f"sandbox pod {pod_name} did not start within {timeout:.0f}s")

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

        inner = WorkerRequest(
            **{
                **req.__dict__,
                "cwd": WORK,
                "builtin_sandbox": False,
                "mcp_servers": {k: v for k, v in req.mcp_servers.items() if not v.get("env")},
                "env": {"CLAUDE_CODE_SUBPROCESS_ENV_SCRUB": "0" if self.egress_proxy_url else "1"},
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
            "metadata": {"name": name, "labels": {"app": "devtwin-sandbox", "devtwin.io/backend": self.name}},
            "stringData": string_data,
        }
        self._active_claims.add(name)
        await self.kube.create("secrets", secret)
        try:
            claim = self.claim_spec(name, name, req, devtwin_id, thread_id=thread_id)
            await self.kube.create_custom(AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, claim)
            audit("sandbox.claim_created", claim=name, template=self.template_name, **corr)
            pod_name = await self._wait_bound(name)
            await self._wait_pod_started(pod_name)
            audit("sandbox.started", claim=name, pod=pod_name, template=self.template_name, **corr)

            async def pump() -> None:
                async for line in self.kube.follow_logs(pod_name, self.container_name):
                    col.feed(line)

            try:
                await asyncio.wait_for(pump(), timeout=req.timeout_ms / 1000 + 60)
            except TimeoutError:
                col.final = {"subtype": "error_timeout", "is_error": True, "result": "sandbox wall-clock timeout"}
            pod = await self.kube.get("pods", pod_name) or {}
            audit("sandbox.finished", claim=name, pod=pod_name, phase=pod.get("status", {}).get("phase"), **corr)
        except KubeError as e:
            audit("sandbox.error", claim=name, error=str(e), **corr)
            col.final = col.final or {"subtype": "error_sandbox", "is_error": True, "result": str(e)}
        finally:
            try:
                await self.kube.delete_custom(AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, name)
            finally:
                try:
                    await self.kube.delete("secrets", name)
                finally:
                    self._active_claims.discard(name)
        return col.result(backend=self.name)

    async def sweep_orphans(self, active_pods: set[str] | None = None) -> int:
        """Delete stale SandboxClaims and secrets left behind after orchestrator crashes."""
        protected = set(self._active_claims) | set(active_pods or ())
        deleted = 0

        claims = await self.kube.list_custom(
            AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, label_selector=SANDBOX_LABEL_SELECTOR
        )
        for claim in claims:
            name = str((claim.get("metadata") or {}).get("name") or "")
            if not name.startswith(SANDBOX_PREFIX) or name in protected:
                continue
            await self.kube.delete_custom(AGENT_SANDBOX_GROUP, AGENT_SANDBOX_VERSION, SANDBOX_CLAIMS_PLURAL, name)
            audit("sandbox.orphan_swept", kind="sandboxclaim", name=name)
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
