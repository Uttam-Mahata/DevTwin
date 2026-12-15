"""Plugin registry.

Providers are resolved by (kind, name). Built-ins and third-party packages register through
Python entry points (see pyproject ``[project.entry-points."devtwin.*"]``); code can also call
``register()`` directly (handy in tests). Adding a custom provider means writing
one class that satisfies the protocol in ``devtwin.providers.base`` and registering it — no core edits.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from typing import Any, Literal

Kind = Literal[
    "channels",
    "codehosts",
    "llms",
    "embedders",
    "sanitizers",
    "sandboxes",
    "locks",
    "telemetry",
    "memory",
]

_SINGULAR: dict[str, str] = {
    "channels": "channel",
    "codehosts": "codehost",
    "llms": "llm",
    "embedders": "embedder",
    "sanitizers": "sanitizer",
    "sandboxes": "sandbox",
    "locks": "lock",
    "telemetry": "telemetry",
    "memory": "memory",
}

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
        label = _SINGULAR.get(kind, kind.rstrip("s"))
        raise LookupError(f"no {label} provider named {name!r} (known: {known})") from None
    if hasattr(obj, "load") and not isinstance(obj, type):  # lazy EntryPoint
        obj = obj.load()
        _registry[kind][name] = obj
    return obj


def available(kind: Kind) -> list[str]:
    _load_entry_points(kind)
    return sorted(_registry.get(kind, {}))


class ProviderFactory:
    """Factory for resolving and instantiating registered DevTwin providers."""

    @classmethod
    def resolve(cls, kind: Kind, name: str) -> type:
        return resolve(kind, name)

    @classmethod
    def available(cls, kind: Kind) -> list[str]:
        return available(kind)

    @classmethod
    def create(cls, kind: Kind, name: str, *args: Any, **kwargs: Any) -> Any:
        provider_cls = resolve(kind, name)
        return provider_cls(*args, **kwargs)

    @classmethod
    def create_from_ref(cls, kind: Kind, ref: Any, *args: Any, **kwargs: Any) -> Any:
        """Instantiate a provider from a ``PluginRef`` (passing ``ref.settings``).

        Providers that expose ``from_settings(settings, options=...)`` are constructed
        through that classmethod; all other providers receive ``ref.settings`` as the
        final positional argument (matching channel/codehost/llm/embedder/sanitizer).
        """
        provider_cls = resolve(kind, ref.provider)
        if hasattr(provider_cls, "from_settings"):
            if "options" not in kwargs:
                kwargs["options"] = ref.settings
            return provider_cls.from_settings(*args, **kwargs)
        return provider_cls(*args, ref.settings, **kwargs)
