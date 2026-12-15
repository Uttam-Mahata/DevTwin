"""Minimal in-cluster Kubernetes REST client (service-account auth) — just what the sandbox backends need."""

from __future__ import annotations

import asyncio
import json
import os
import ssl
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import Any

import httpx

SA_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")
_RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})


class KubeError(RuntimeError):
    pass


class _ServiceAccountAuth(httpx.Auth):
    """Re-reads the projected service-account token on every request so rotations are seamless."""

    def __init__(self, token_path: Path):
        self._token_path = token_path

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        token = self._token_path.read_text().strip()
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


def _retry_delay(attempt: int, response: httpx.Response | None, base_delay: float, max_delay: float) -> float:
    if response is not None:
        raw = response.headers.get("Retry-After", "")
        if raw.isdigit():
            return min(float(raw), max_delay)
    return min(base_delay * (2**attempt), max_delay)


class Kube:
    def __init__(
        self,
        namespace: str | None = None,
        *,
        sa_dir: Path = SA_DIR,
        http_client: httpx.AsyncClient | None = None,
        max_retries: int = 3,
        retry_base_delay: float = 0.25,
        retry_max_delay: float = 4.0,
    ):
        self._sa_dir = sa_dir
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._retry_max_delay = retry_max_delay
        self._owns_client = http_client is None

        if http_client is not None:
            self.base = str(http_client.base_url).rstrip("/")
            self.namespace = namespace or "default"
            self._client = http_client
            return

        host = os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        token_path = sa_dir / "token"
        if not host or not token_path.exists():
            raise KubeError("not running in a Kubernetes pod with a service account")
        self.base = f"https://{host}:{port}"
        self.namespace = namespace or (sa_dir / "namespace").read_text().strip()
        ctx = ssl.create_default_context(cafile=str(sa_dir / "ca.crt"))
        self._client = httpx.AsyncClient(
            base_url=self.base,
            verify=ctx,
            timeout=30.0,
            auth=_ServiceAccountAuth(token_path),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _ns(self, kind: str, name: str = "") -> str:
        return f"/api/v1/namespaces/{self.namespace}/{kind}" + (f"/{name}" if name else "")

    def _custom_ns(self, group: str, version: str, plural: str, name: str = "") -> str:
        return f"/apis/{group}/{version}/namespaces/{self.namespace}/{plural}" + (f"/{name}" if name else "")

    async def _request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                r = await self._client.request(method, url, **kwargs)
            except httpx.TransportError as exc:
                last_exc = exc
                if attempt >= self._max_retries:
                    raise KubeError(f"{method} {url}: {exc}") from exc
                await asyncio.sleep(_retry_delay(attempt, None, self._retry_base_delay, self._retry_max_delay))
                continue
            if r.status_code in _RETRY_STATUSES and attempt < self._max_retries:
                await asyncio.sleep(_retry_delay(attempt, r, self._retry_base_delay, self._retry_max_delay))
                continue
            return r
        raise KubeError(f"{method} {url}: {last_exc}")

    async def create(self, kind: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self._request("POST", self._ns(kind), json=body)
        if r.status_code >= 300:
            raise KubeError(f"create {kind}: {r.status_code} {r.text[:400]}")
        return r.json()

    async def get(self, kind: str, name: str) -> dict[str, Any] | None:
        r = await self._request("GET", self._ns(kind, name))
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise KubeError(f"get {kind}/{name}: {r.status_code} {r.text[:300]}")
        return r.json()

    async def list(self, kind: str, label_selector: str = "") -> list[dict[str, Any]]:
        params = {"labelSelector": label_selector} if label_selector else None
        r = await self._request("GET", self._ns(kind), params=params)
        if r.status_code >= 300:
            raise KubeError(f"list {kind}: {r.status_code} {r.text[:300]}")
        return list(r.json().get("items") or [])

    async def delete(self, kind: str, name: str) -> None:
        r = await self._request(
            "DELETE",
            self._ns(kind, name),
            content=json.dumps({"gracePeriodSeconds": 0, "propagationPolicy": "Background"}),
            headers={"Content-Type": "application/json"},
        )
        if r.status_code >= 300 and r.status_code != 404:
            raise KubeError(f"delete {kind}/{name}: {r.status_code} {r.text[:300]}")

    async def create_custom(self, group: str, version: str, plural: str, body: dict[str, Any]) -> dict[str, Any]:
        r = await self._request("POST", self._custom_ns(group, version, plural), json=body)
        if r.status_code >= 300:
            raise KubeError(f"create {group}/{version}/{plural}: {r.status_code} {r.text[:400]}")
        return r.json()

    async def get_custom(self, group: str, version: str, plural: str, name: str) -> dict[str, Any] | None:
        r = await self._request("GET", self._custom_ns(group, version, plural, name))
        if r.status_code == 404:
            return None
        if r.status_code >= 300:
            raise KubeError(f"get {group}/{version}/{plural}/{name}: {r.status_code} {r.text[:300]}")
        return r.json()

    async def list_custom(
        self, group: str, version: str, plural: str, label_selector: str = ""
    ) -> list[dict[str, Any]]:
        params = {"labelSelector": label_selector} if label_selector else None
        r = await self._request("GET", self._custom_ns(group, version, plural), params=params)
        if r.status_code >= 300:
            raise KubeError(f"list {group}/{version}/{plural}: {r.status_code} {r.text[:300]}")
        return list(r.json().get("items") or [])

    async def delete_custom(self, group: str, version: str, plural: str, name: str) -> None:
        r = await self._request(
            "DELETE",
            self._custom_ns(group, version, plural, name),
            content=json.dumps({"gracePeriodSeconds": 0, "propagationPolicy": "Background"}),
            headers={"Content-Type": "application/json"},
        )
        if r.status_code >= 300 and r.status_code != 404:
            raise KubeError(f"delete {group}/{version}/{plural}/{name}: {r.status_code} {r.text[:300]}")

    async def follow_logs(self, pod: str, container: str) -> AsyncIterator[str]:
        async with self._client.stream(
            "GET",
            self._ns("pods", pod) + "/log",
            params={"container": container, "follow": "true"},
            timeout=None,
        ) as r:
            if r.status_code >= 300:
                raise KubeError(f"logs {pod}: {r.status_code} {(await r.aread())[:300]!r}")
            async for line in r.aiter_lines():
                yield line
