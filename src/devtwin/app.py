"""HTTP surface: health probes, provider webhooks, local injection (dev) and admin inspection."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import logging
import os
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

from devtwin.audit import audit
from devtwin.config import Settings, Topology
from devtwin.graph.builder import build_graph
from devtwin.providers.local import LocalChannel
from devtwin.providers.rest import SignedChannel, close_client
from devtwin.runtime.services import open_services
from devtwin.runtime.supervisor import Supervisor

log = logging.getLogger(__name__)


def _basic_ok(auth: str | None, secret: str) -> bool:
    if not secret:
        return False
    if not auth or not auth.lower().startswith("basic "):
        return False
    try:
        _, _, pw = base64.b64decode(auth[6:]).decode().partition(":")
    except Exception:
        return False
    return hmac.compare_digest(pw, secret)


async def _probe_health(svc: Any) -> dict[str, Any]:
    out: dict[str, Any] = {}
    ok = True
    for tid, tc in svc.devtwins.items():
        res: dict[str, bool] = {}
        for n, c in tc.channels.items():
            try:
                res[f"channel:{n}"] = bool(await c.health())
            except Exception:
                res[f"channel:{n}"] = False
        for n, c in tc.codehosts.items():
            try:
                res[f"codehost:{n}"] = bool(await c.health())
            except Exception:
                res[f"codehost:{n}"] = False
        ok &= all(res.values())
        out[tid] = res
    return {"ok": ok, "devtwins": out, "checked_at": datetime.now(UTC).isoformat()}


def create_app(
    settings: Settings,
    topo: Topology,
    *,
    run_ingestion: bool = True,
    readyz_interval_s: float = 30.0,
) -> FastAPI:
    admin_token = os.environ.get("DEVTWIN_ADMIN_TOKEN", "")
    probe_interval = float(os.environ.get("DEVTWIN_READYZ_INTERVAL_S", str(readyz_interval_s)))

    async def _health_loop(app: FastAPI) -> None:
        while True:
            try:
                app.state.health_cache = await _probe_health(app.state.svc)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("background health probe failed: %s", exc)
                app.state.health_cache = {
                    "ok": False,
                    "devtwins": {},
                    "checked_at": datetime.now(UTC).isoformat(),
                }
            await asyncio.sleep(max(1.0, probe_interval))

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):
        async with open_services(settings, topo) as svc:
            graph = build_graph(svc)
            sup = Supervisor(svc, graph)
            app.state.svc, app.state.graph, app.state.sup = svc, graph, sup
            if hasattr(svc.bridge, "sweep_orphans"):
                try:
                    swept = await svc.bridge.sweep_orphans()
                    audit("startup.sweep_orphans", swept=swept)
                except Exception as exc:
                    log.warning("startup sweep_orphans failed: %s", exc)
                    audit("startup.sweep_orphans_failed", error=str(exc))
            app.state.health_cache = await _probe_health(svc)
            health_task = asyncio.create_task(_health_loop(app))
            task = asyncio.create_task(sup.run_forever()) if run_ingestion else None
            audit("app.started", devtwins=list(svc.devtwins), db=bool(settings.database_url))
            try:
                yield
            finally:
                health_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await health_task
                if task:
                    task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await task
                try:
                    await asyncio.wait_for(sup.drain(), timeout=30)
                except TimeoutError:
                    log.warning("graceful shutdown timed out waiting for in-flight turns")
                    audit("app.shutdown_timeout")
                await close_client()

    app = FastAPI(title="devtwin", lifespan=lifespan)

    def _admin(auth: str | None) -> None:
        if not admin_token or not auth or not hmac.compare_digest(auth, f"Bearer {admin_token}"):
            raise HTTPException(401, "admin token required")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz() -> dict[str, str]:
        cache = getattr(app.state, "health_cache", None)
        if cache is None:
            cache = await _probe_health(app.state.svc)
            app.state.health_cache = cache
        if not cache.get("ok", False):
            raise HTTPException(503, {"status": "not_ready"})
        return {"status": "ready"}

    @app.get("/admin/health")
    async def admin_health(refresh: bool = False, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _admin(authorization)
        cache = getattr(app.state, "health_cache", None)
        if refresh or cache is None:
            cache = await _probe_health(app.state.svc)
            app.state.health_cache = cache
        return {
            "status": "ready" if cache.get("ok", False) else "not_ready",
            "devtwins": cache.get("devtwins", {}),
            "checked_at": cache.get("checked_at"),
        }

    @app.get("/admin/metrics", response_class=PlainTextResponse)
    async def admin_metrics(authorization: str | None = Header(default=None)) -> PlainTextResponse:
        _admin(authorization)
        telemetry = getattr(app.state.svc, "telemetry", None)
        text = telemetry.render_prometheus() if telemetry is not None else ""
        return PlainTextResponse(text, media_type="text/plain; version=0.0.4; charset=utf-8")

    @app.post("/hooks/{devtwin_id}/{channel}")
    async def webhook(devtwin_id: str, channel: str, request: Request) -> dict[str, Any]:
        svc = app.state.svc
        try:
            ch = svc.devtwin(devtwin_id).channels[channel]
        except KeyError:
            raise HTTPException(404, "unknown devtwin/channel") from None
        raw = await request.body()
        if not ch.verify_webhook(request.headers, raw, fallback_secret=settings.azdo_webhook_secret):
            raise HTTPException(401)
        try:
            body = json.loads(raw)
            if not isinstance(body, dict):
                raise ValueError
            if isinstance(ch, SignedChannel) and (response := ch.challenge(body)):
                return response
            events = ch.parse_webhook(dict(request.headers), body)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise HTTPException(400, "Invalid webhook payload or configuration") from exc
        return {"results": [await app.state.sup.handle(ev) for ev in events]}

    @app.post("/local/{devtwin_id}/{channel}/inject")
    async def inject(devtwin_id: str, channel: str, body: dict[str, Any],
                     authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _admin(authorization)
        ch = app.state.svc.devtwin(devtwin_id).channels.get(channel)
        if not isinstance(ch, LocalChannel):
            raise HTTPException(400, "injection is only allowed into local channels")
        ev = ch.make_event(**body)
        return {"thread_id": ev.thread_id, "result": await app.state.sup.handle(ev)}

    @app.get("/admin/threads/{thread_id}")
    async def thread_state(thread_id: str, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _admin(authorization)
        snap = await app.state.graph.aget_state({"configurable": {"thread_id": thread_id}})
        vals = dict(snap.values or {})
        vals["messages"] = [{"type": m.type, "name": getattr(m, "name", None), "content": m.content}
                            for m in vals.get("messages", [])]
        return {"next": list(snap.next or []), "values": vals,
                "interrupts": [i.value for t in (snap.tasks or []) for i in (t.interrupts or [])]}

    @app.post("/admin/gc")
    async def gc(max_idle_hours: float = 48, authorization: str | None = Header(default=None)) -> dict[str, Any]:
        """Called by the gc CronJob (the workspace PVC is RWO, so GC runs inside the owning pod)."""
        _admin(authorization)
        from devtwin.maintenance import gc_all

        return await gc_all(app.state.svc, max_idle_hours)

    @app.post("/admin/sync-mirrors")
    async def sync(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _admin(authorization)
        from devtwin.maintenance import sync_mirrors

        return await sync_mirrors(app.state.svc)

    @app.get("/admin/outbox/{devtwin_id}/{channel}")
    async def outbox(devtwin_id: str, channel: str, authorization: str | None = Header(default=None)) -> list[Any]:
        _admin(authorization)
        ch = app.state.svc.devtwin(devtwin_id).channels.get(channel)
        return getattr(ch, "sent", [])

    return app
