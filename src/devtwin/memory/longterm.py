"""Long-term memory tiers on a LangGraph ``BaseStore`` (PostgresStore + pgvector in prod).

Namespaces are scoped per devtwin, with an optional team tier shared by every devtwin in the team:

  ("devtwin", <devtwin_id>, "semantic", <repo_or_global>)   personal facts, ownership, style rules
  ("team", <team_id>, "semantic", <repo_or_global>)   team-wide facts (shared across devtwins)
  ("devtwin", <devtwin_id>, "episodic")                     distilled {problem, root_cause, resolution, pr_url}
  ("team", <team_id>, "episodic")                     mirrored when the team enables shared_episodic
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from langgraph.store.base import BaseStore

from devtwin.config import TeamProfile, DevTwinProfile
from devtwin.domain import Episode


@dataclass
class Recall:
    text: str
    score: float
    namespace: tuple[str, ...]


def semantic_ns(devtwin: DevTwinProfile, scope: str = "global") -> tuple[str, ...]:
    return ("devtwin", devtwin.id, "semantic", scope)


def team_semantic_ns(team_id: str, scope: str = "global") -> tuple[str, ...]:
    return ("team", team_id, "semantic", scope)


class LongTermMemory:
    def __init__(self, store: BaseStore):
        self.store = store

    async def remember(self, devtwin: DevTwinProfile, fact: str, *, scope: str = "global", team: bool = False,
                       source: str = "self_dm") -> str:
        key = uuid.uuid4().hex
        ns = team_semantic_ns(devtwin.team, scope) if team and devtwin.team else semantic_ns(devtwin, scope)
        await self.store.aput(ns, key, {"text": fact, "source": source, "author": devtwin.id,
                                        "at": datetime.now(UTC).isoformat()})
        return key

    async def record_episode(self, devtwin: DevTwinProfile, team: TeamProfile | None, ep: Episode,
                             thread_id: str) -> str:
        key = uuid.uuid4().hex
        text = f"Problem: {ep.problem}\nRoot cause: {ep.root_cause}\nResolution: {ep.resolution}"
        if ep.pr_url:
            text += f"\nPR: {ep.pr_url}"
        value = {"text": text, **ep.model_dump(), "thread_id": thread_id, "author": devtwin.id,
                 "at": datetime.now(UTC).isoformat()}
        await self.store.aput(("devtwin", devtwin.id, "episodic"), key, value)
        if team and team.shared_episodic:
            await self.store.aput(("team", team.id, "episodic"), key, value)
        return key

    async def _search(self, prefixes: list[tuple[str, ...]], query: str, k: int, min_score: float) -> list[Recall]:
        hits: dict[str, Recall] = {}
        for p in prefixes:
            for item in await self.store.asearch(p, query=query, limit=k):
                score = item.score if item.score is not None else 0.0
                text = str(item.value.get("text", ""))
                if score >= min_score and (text not in hits or hits[text].score < score):
                    hits[text] = Recall(text, score, tuple(item.namespace))
        return sorted(hits.values(), key=lambda r: -r.score)[:k]

    async def recall_semantic(self, devtwin: DevTwinProfile, query: str) -> list[Recall]:
        r = devtwin.retrieval
        prefixes = [("devtwin", devtwin.id, "semantic")] + ([("team", devtwin.team, "semantic")] if devtwin.team else [])
        return await self._search(prefixes, query, r.semantic_k, r.semantic_min_score)

    async def recall_episodic(self, devtwin: DevTwinProfile, team: TeamProfile | None, query: str) -> list[Recall]:
        r = devtwin.retrieval
        prefixes = [("devtwin", devtwin.id, "episodic")]
        if team and team.shared_episodic:
            prefixes.append(("team", team.id, "episodic"))
        return await self._search(prefixes, query, r.episodic_k, r.episodic_min_score)
