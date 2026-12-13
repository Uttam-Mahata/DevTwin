"""Dependency container: builds every plugin from config, once per process.

``Services`` holds process-wide singletons (LLM, embedder, store, checkpointer); ``DevTwinContext`` holds
everything bound to one devtwin's identity (channels, code hosts, worktrees). Adding a devtwin = adding a
YAML block; adding a provider = registering a class.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from devtwin import registry
from devtwin.config import Settings, TeamProfile, Topology, DevTwinProfile
from devtwin.embeddings.base import Embedder
from devtwin.execution.worker_bridge import WorkerBridge
from devtwin.execution.worktree import WorktreeManager
from devtwin.llm.base import LLM
from devtwin.memory.longterm import LongTermMemory
from devtwin.providers.base import ChannelProvider, CodeHostProvider, ProviderContext
from devtwin.runtime.ledger import Ledger, MemoryLedger, PostgresLedger


@dataclass
class DevTwinContext:
    profile: DevTwinProfile
    team: TeamProfile | None
    channels: dict[str, ChannelProvider]
    codehosts: dict[str, CodeHostProvider]
    worktrees: WorktreeManager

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
    bridge: Any  # WorkerBridge | SandboxPodBridge (same run() contract)
    devtwins: dict[str, DevTwinContext] = field(default_factory=dict)
    pool: Any = None

    @property
    def memory(self) -> LongTermMemory:
        return LongTermMemory(self.store)

    def devtwin(self, devtwin_id: str) -> DevTwinContext:
        return self.devtwins[devtwin_id]


def make_engineer_bridge(settings: Settings):
    if settings.worker_backend == "gvisor_pod":
        from devtwin.execution.sandbox_pod import SandboxPodBridge

        return SandboxPodBridge(image=settings.sandbox_image, pvc=settings.sandbox_pvc,
                                workspace_root=str(settings.workspace), runtime_class=settings.sandbox_runtime_class,
                                token_file=settings.claude_token_file, cpu=settings.sandbox_cpu,
                                memory=settings.sandbox_memory, node_name=settings.sandbox_node_name or None)
    if settings.worker_backend != "subprocess":
        raise ValueError(f"unknown worker_backend {settings.worker_backend!r}")
    return WorkerBridge(settings.worker_cmd, settings.claude_token_file)


def build_devtwin(settings: Settings, topo: Topology, profile: DevTwinProfile) -> DevTwinContext:
    def make(kind, ref):
        cls = registry.resolve(kind, ref.provider)
        return cls(ProviderContext(settings, profile, ref.instance_name()), ref.settings)

    channels = {c.instance_name(): make("channels", c) for c in profile.channels}
    codehosts = {c.instance_name(): make("codehosts", c) for c in profile.codehosts}
    if profile.command_channel not in channels:
        raise ValueError(f"devtwin {profile.id}: command_channel {profile.command_channel!r} is not a configured channel")
    return DevTwinContext(profile, topo.team(profile.team), channels, codehosts,
                       WorktreeManager(settings.workspace, profile.id))


@contextlib.asynccontextmanager
async def open_services(settings: Settings, topo: Topology) -> AsyncIterator[Services]:
    llm = registry.resolve("llms", topo.llm.provider)(settings, topo.llm.settings)
    embedder = registry.resolve("embedders", topo.embedder.provider)(topo.embedder.settings)
    sanitizer = registry.resolve("sanitizers", topo.sanitizer.provider)(topo.sanitizer.settings)
    bridge = make_engineer_bridge(settings)
    index = {"dims": embedder.dims, "embed": embedder.embed, "fields": ["text"]}

    devtwins = {p.id: build_devtwin(settings, topo, p) for p in topo.devtwins}

    if not settings.database_url:
        yield Services(settings, topo, llm, embedder, sanitizer, InMemoryStore(index=index), InMemorySaver(),
                       MemoryLedger(), bridge, devtwins)
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
    from langgraph.store.postgres.aio import AsyncPostgresStore
    from psycopg.rows import dict_row
    from psycopg_pool import AsyncConnectionPool

    async with AsyncConnectionPool(
        settings.database_url, min_size=1, max_size=10, open=False,
        kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row},
    ) as pool:
        saver = AsyncPostgresSaver(pool)
        store = AsyncPostgresStore(pool, index={**index, "ann_index_config": {"kind": "hnsw"},
                                                "distance_type": "cosine"})
        ledger = PostgresLedger(pool)
        await saver.setup()
        await store.setup()
        await ledger.setup()
        yield Services(settings, topo, llm, embedder, sanitizer, store, saver, ledger, bridge, devtwins, pool)
