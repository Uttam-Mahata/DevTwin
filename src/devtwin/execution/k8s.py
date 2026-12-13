"""Minimal in-cluster Kubernetes REST client (service-account auth) — just what the sandbox backend needs."""

from __future__ import annotations

import json
import os
import ssl
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


class KubeError(RuntimeError):
    pass


class Kube:
    def __init__(self, namespace: str | None = None):
        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        if not host or not (SA_DIR / "token").exists():
            raise KubeError("not running in a Kubernetes pod with a service account")
        self.base = f"https://{host}:{port}"
        self.namespace = namespace or (SA_DIR / "namespace").read_text().strip()
        self._ctx = ssl.create_default_context(cafile=str(SA_DIR / "ca.crt"))

    def _client(self, timeout: float | None = 30) -> httpx.AsyncClient:
        token = (SA_DIR / "token").read_text().strip()  # re-read: projected tokens rotate
        return httpx.AsyncClient(base_url=self.base, verify=self._ctx, timeout=timeout,
                                 headers={"Authorization": f"Bearer {token}"})

    def _ns(self, kind: str, name: str = "") -> str:
        return f"/api/v1/namespaces/{self.namespace}/{kind}" + (f"/{name}" if name else "")

    async def create(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        async with self._client() as c:
            r = await c.post(self._ns(kind), json=body)
        if r.status_code >= 300:
            raise KubeError(f"create {kind}: {r.status_code} {r.text[:400]}")
        return r.json()

    async def get(self, kind: str, name: str) -> dict[str, Any] | None:
        async with self._client() as c:
            r = await c.get(self._ns(kind, name))
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise KubeError(f"get {kind}/{name}: {r.status_code} {r.text[:300]}")
        return r.json()

    async def delete(self, kind: str, name: str) -> None:
        async with self._client() as c:
            await c.request("DELETE", self._ns(kind, name),
                            content=json.dumps({"gracePeriodSeconds": 0, "propagationPolicy": "Background"}),
                            headers={"Content-Type": "application/json"})

    async def follow_logs(self, pod: str, container: str) -> AsyncIterator[str]:
        async with self._client(timeout=None) as c, c.stream(
            "GET", self._ns("pods", pod) + "/log", params={"container": container, "follow": "true"}
        ) as r:
            if r.status_code >= 300:
                raise KubeError(f"logs {pod}: {r.status_code} {(await r.aread())[:300]!r}")
            async for line in r.aiter_lines():
                yield line
