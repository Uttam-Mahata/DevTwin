"""``devtwin`` command line: serve | check | gc | sync-mirrors | remember | providers."""

from __future__ import annotations

import argparse
import asyncio
import json

from devtwin import registry
from devtwin.audit import setup_logging
from devtwin.config import Settings, load_topology


def _load(args):
    settings = Settings()
    if getattr(args, "config", None):
        settings.config_file = args.config
    return settings, load_topology(settings.config_file)


def cmd_serve(args) -> None:
    import uvicorn

    from devtwin.app import create_app

    settings, topo = _load(args)
    uvicorn.run(create_app(settings, topo), host=settings.http_host, port=settings.http_port, log_level="info")


def cmd_check(args) -> None:
    settings, topo = _load(args)
    from devtwin.runtime.services import build_devtwin

    for p in topo.devtwins:
        build_devtwin(settings, topo, p)
    print(json.dumps({"devtwins": [t.id for t in topo.devtwins], "teams": [t.id for t in topo.teams],
                      "llm": topo.llm.provider, "embedder": topo.embedder.provider}, indent=2))


def cmd_providers(args) -> None:
    for kind in ("channels", "codehosts", "llms", "embedders", "sanitizers"):
        print(f"{kind}: {', '.join(registry.available(kind))}")


async def _gc(args) -> None:
    from devtwin.maintenance import gc_all
    from devtwin.runtime.services import open_services

    settings, topo = _load(args)
    async with open_services(settings, topo) as svc:
        print(json.dumps(await gc_all(svc, args.max_idle_hours)))


async def _sync(args) -> None:
    from devtwin.maintenance import sync_mirrors
    from devtwin.runtime.services import open_services

    settings, topo = _load(args)
    async with open_services(settings, topo) as svc:
        print(json.dumps(await sync_mirrors(svc)))


async def _remember(args) -> None:
    from devtwin.runtime.services import open_services

    settings, topo = _load(args)
    async with open_services(settings, topo) as svc:
        p = svc.devtwin(args.devtwin).profile
        key = await svc.memory.remember(p, args.fact, scope=args.scope, team=args.team, source="cli")
        print(key)


async def _search(args) -> None:
    from devtwin.runtime.services import open_services

    settings, topo = _load(args)
    async with open_services(settings, topo) as svc:
        items = await svc.store.asearch(tuple(args.namespace.split(",")), query=args.query or None, limit=args.limit)
        print(json.dumps([{"ns": i.namespace, "key": i.key, "score": i.score, "text": i.value.get("text")}
                          for i in items], indent=1))


def main() -> None:
    ap = argparse.ArgumentParser(prog="devtwin")
    ap.add_argument("--config", help="path to devtwins.yaml (default $DEVTWIN_CONFIG_FILE)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("serve")
    sub.add_parser("check")
    sub.add_parser("providers")
    g = sub.add_parser("gc")
    g.add_argument("--max-idle-hours", type=float, default=48)
    sub.add_parser("sync-mirrors")
    r = sub.add_parser("remember")
    r.add_argument("devtwin")
    r.add_argument("fact")
    r.add_argument("--scope", default="global")
    r.add_argument("--team", action="store_true")
    sm = sub.add_parser("search-memory", help="e.g. devtwin search-memory team,platform,episodic --query 'login 500'")
    sm.add_argument("namespace")
    sm.add_argument("--query", default="")
    sm.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()
    setup_logging(Settings().log_level)
    {"serve": cmd_serve, "check": cmd_check, "providers": cmd_providers,
     "gc": lambda a: asyncio.run(_gc(a)), "sync-mirrors": lambda a: asyncio.run(_sync(a)),
     "remember": lambda a: asyncio.run(_remember(a)), "search-memory": lambda a: asyncio.run(_search(a))}[args.cmd](args)


if __name__ == "__main__":
    main()
