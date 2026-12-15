"""Dependency container: builds every plugin from config, once per process.

``Services`` holds process-wide singletons (LLM, embedder, store, checkpointer, locks, telemetry);
``DevTwinContext`` holds everything bound to one devtwin's identity (channels, code hosts, worktrees,
concurrency semaphore). Adding a devtwin = adding a YAML block; adding a provider = registering a class.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from devtwin import registry
from devtwin.config import DevTwinProfile, Settings, TeamProfile, Topology
from devtwin.embeddings.base import Embedder
from devtwin.execution.worker_bridge import WorkerBridge
from devtwin.execution.worktree import WorktreeManager
from devtwin.llm.base import LLM
from devtwin.memory.longterm import LongTermMemory, configure_pgvector_session
from devtwin.providers.base import ChannelProvider, CodeHostProvider, ProviderContext
from devtwin.runtime.ledger import Ledger, MemoryLedger, PostgresLedger
from devtwin.runtime.locks import LockProvider, MemoryLockProvider, PostgresLockProvider
from devtwin.runtime.telemetry import AuditTelemetryProvider, OtelTelemetryProvider, TelemetryProvider


def _resolve_optional(kind: str, name: str, fallbacks: dict[str, type]) -> type:
    """Resolve a provider via ``registry`` (supporting both current and extended ``Kind``) with local fallback."""
    try:
        return registry.resolve(kind, name)  # type: ignore[arg-type]
    except (LookupError, KeyError):
        if name in fallbacks:
            return fallbacks[name]
        raise


@dataclass
class DevTwinContext:
    profile: DevTwinProfile
    team: TeamProfile | None
    channels: dict[str, ChannelProvider]
    codehosts: dict[str, CodeHostProvider]
    worktrees: WorktreeManager
    semaphore: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(2))

    @property
    def command_channel(self) -> ChannelProvider:
        return self.channels[self.profile.command_channel]

    def codehost_for(self, repo_name: str | None) -> CodeHostProvider | None:
        repo = self.profile.repo(repo_name) if repo_name else None
        name = repo.codehost if repo and repo.codehost else next(iter(self.codehosts), None)
        return self.codehosts.get(name) if name else None

    def token_file(self, settings: Settings) -> str:
        return self.profile.claude_token_file or settings.claude_token_file


@dataclass
class Services:
    settings: Settings
    topology: Topology
    llm: LLM
    embedder: Embedder
    sanitizer: Any
    store: BaseStore
    checkpointer: BaseCheckpointSaver
    ledger: Ledger
    bridge: Any  # WorkerBackend (WorkerBridge | SandboxPodBridge | AgentSandboxBridge)
    devtwins: dict[str, DevTwinContext] = field(default_factory=dict)
    pool: Any = None
    locks: LockProvider = field(default_factory=MemoryLockProvider)
    telemetry: TelemetryProvider = field(default_factory=AuditTelemetryProvider)
    _memory: Any = None

    @property
    def memory(self) -> LongTermMemory:
        if self._memory is not None:
            return self._memory
        return LongTermMemory(self.store)

    def devtwin(self, devtwin_id: str) -> DevTwinContext:
        return self.devtwins[devtwin_id]


def make_engineer_bridge(settings: Settings):
    """Resolve the configured worker/sandbox backend via ProviderFactory/registry with legacy fallback."""
    backend = settings.worker_backend
    try:
        cls = registry.resolve("sandboxes", backend)  # type: ignore[arg-type]
    except (LookupError, KeyError):
        cls = None
    if cls is not None:
        if hasattr(cls, "from_settings"):
            return cls.from_settings(settings)
        return cls(settings)

    if backend == "gvisor_pod":
        from devtwin.execution.sandbox_pod import SandboxPodBridge

        if hasattr(SandboxPodBridge, "from_settings"):
            return SandboxPodBridge.from_settings(settings)
        kwargs: dict[str, Any] = {
            "image": settings.sandbox_image,
            "pvc": settings.sandbox_pvc,
            "workspace_root": str(settings.workspace),
            "runtime_class": settings.sandbox_runtime_class,
            "token_file": settings.claude_token_file,
            "cpu": settings.sandbox_cpu,
            "memory": settings.sandbox_memory,
            "node_name": settings.sandbox_node_name or None,
        }
        if egress_proxy := getattr(settings, "sandbox_egress_proxy", ""):
            kwargs["egress_proxy_url"] = egress_proxy
        return SandboxPodBridge(**kwargs)
    if backend == "agent_sandbox":
        from devtwin.execution.agent_sandbox import AgentSandboxBridge

        return AgentSandboxBridge.from_settings(settings)
    if backend != "subprocess":
        raise ValueError(f"unknown worker_backend {backend!r}")
    return WorkerBridge(settings.worker_cmd, settings.claude_token_file)


def make_locks(topo: Topology, pool: Any = None) -> LockProvider:
    ref = getattr(topo, "locks", None)
    provider = ref.provider if ref is not None else "auto"
    opts = ref.settings if ref is not None else {}
    if provider == "auto":
        provider = "postgres" if pool is not None else "memory"
    cls = _resolve_optional("locks", provider, {"memory": MemoryLockProvider, "postgres": PostgresLockProvider})
    if provider == "postgres":
        return cls(pool=pool, settings=opts)
    return cls(settings=opts)


def make_telemetry(topo: Topology) -> TelemetryProvider:
    ref = getattr(topo, "telemetry", None)
    provider = ref.provider if ref is not None else "audit"
    opts = ref.settings if ref is not None else {}
    cls = _resolve_optional("telemetry", provider, {"audit": AuditTelemetryProvider, "otel": OtelTelemetryProvider})
    return cls(settings=opts)


def make_memory(topo: Topology, store: BaseStore) -> LongTermMemory:
    ref = getattr(topo, "memory", None)
    if ref is None:
        return LongTermMemory(store)
    try:
        return registry.ProviderFactory.create_from_ref("memory", ref, store)
    except (LookupError, KeyError):
        if ref.provider == "default":
            return LongTermMemory(store, ref.settings)
        raise


def build_devtwin(settings: Settings, topo: Topology, profile: DevTwinProfile) -> DevTwinContext:
    def make(kind, ref):
        cls = registry.resolve(kind, ref.provider)
        return cls(ProviderContext(settings, profile, ref.instance_name()), ref.settings)

    channels = {c.instance_name(): make("channels", c) for c in profile.channels}
    codehosts = {c.instance_name(): make("codehosts", c) for c in profile.codehosts}
    if profile.command_channel not in channels:
        raise ValueError(
            f"devtwin {profile.id}: command_channel {profile.command_channel!r} is not a configured channel"
        )
    max_conc = max(1, int(getattr(profile.budgets, "max_concurrent_sandboxes", 2)))
    return DevTwinContext(
        profile,
        topo.team(profile.team),
        channels,
        codehosts,
        WorktreeManager(settings.workspace, profile.id),
        semaphore=asyncio.Semaphore(max_conc),
    )


def _attach_ledger_to_channels(devtwins: dict[str, DevTwinContext], ledger: Ledger) -> None:
    for tc in devtwins.values():
        for ch in tc.channels.values():
            if hasattr(ch, "attach_ledger"):
                ch.attach_ledger(ledger)


@contextlib.asynccontextmanager
async def open_services(settings: Settings, topo: Topology) -> AsyncIterator[Services]:
    llm = registry.resolve("llms", topo.llm.provider)(settings, topo.llm.settings)
    embedder = registry.resolve("embedders", topo.embedder.provider)(topo.embedder.settings)
    sanitizer = registry.resolve("sanitizers", topo.sanitizer.provider)(topo.sanitizer.settings)
    bridge = make_engineer_bridge(settings)
    telemetry = make_telemetry(topo)
    index = {"dims": embedder.dims, "embed": embedder.embed, "fields": ["text"]}

    devtwins = {p.id: build_devtwin(settings, topo, p) for p in topo.devtwins}

    if not settings.database_url:
        ledger: Ledger = MemoryLedger()
        _attach_ledger_to_channels(devtwins, ledger)
        locks = make_locks(topo, pool=None)
        store = InMemoryStore(index=index)
        memory = make_memory(topo, store)
        yield Services(
            settings, topo, llm, embedder, sanitizer, store, InMemorySaver(),
            ledger, bridge, devtwins, None, locks, telemetry, memory,
        )
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    async with AsyncConnectionPool(
        settings.database_url, min_size=1, max_size=10, open=False,
        configure=configure_pgvector_session,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    ) as pool:
        saver = AsyncPostgresSaver(pool)
        store = AsyncPostgresStore(
            pool,
            index={**index, "ann_index_config": {"kind": "hnsw"}, "distance_type": "cosine"},
        )
        ledger = PostgresLedger(pool)
        await saver.setup()
        await store.setup()
        await ledger.setup()
        _attach_ledger_to_channels(devtwins, ledger)
        locks = make_locks(topo, pool=pool)
        memory = make_memory(topo, store)
        yield Services(
            settings, topo, llm, embedder, sanitizer, store, saver,
            ledger, bridge, devtwins, pool, locks, telemetry, memory,
        )
