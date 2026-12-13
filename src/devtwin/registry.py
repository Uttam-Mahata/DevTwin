"""Plugin registry.

Providers are resolved by (kind, name). Built-ins and third-party packages register through
Python entry points (see pyproject ``[project.entry-points."devtwin.*"]``); code can also call
``register()`` directly (handy in tests). Adding Slack, Teams, GitHub, Jira, GitLab... means writing
one class that satisfies the protocol in ``devtwin.providers.base`` and registering it — no core edits.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any, Literal

Kind = Literal["channels", "codehosts", "llms", "embedders", "sanitizers"]

_registry: dict[str, dict[str, type]] = {}
_loaded: set[str] = set()


def register(kind: Kind, name: str, cls: type | None = None):
    def deco(c: type) -> type:
        _registry.setdefault(kind, {})[name] = c
        return c

    return deco(cls) if cls is not None else deco


def _load_entry_points(kind: str) -> None:
    if kind in _loaded:
        return
    _loaded.add(kind)
    for ep in entry_points(group=f"devtwin.{kind}"):
        _registry.setdefault(kind, {}).setdefault(ep.name, ep)  # type: ignore[arg-type]


def resolve(kind: Kind, name: str) -> type:
    _load_entry_points(kind)
    try:
        obj: Any = _registry[kind][name]
    except KeyError:
        known = ", ".join(sorted(_registry.get(kind, {}))) or "none"
        raise LookupError(f"no {kind[:-1]} provider named {name!r} (known: {known})") from None
    if hasattr(obj, "load") and not isinstance(obj, type):  # lazy EntryPoint
        obj = obj.load()
        _registry[kind][name] = obj
    return obj


def available(kind: Kind) -> list[str]:
    _load_entry_points(kind)
    return sorted(_registry.get(kind, {}))
