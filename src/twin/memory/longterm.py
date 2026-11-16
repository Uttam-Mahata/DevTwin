"""Long-term memory tiers on a LangGraph ``BaseStore`` (PostgresStore + pgvector in prod).

Namespaces are scoped per twin, with an optional team tier shared by every twin in the team:

  ("twin", <twin_id>, "semantic", <repo_or_global>)   personal facts, ownership, style rules
  ("team", <team_id>, "semantic", <repo_or_global>)   team-wide facts (shared across twins)
  ("twin", <twin_id>, "episodic")                     distilled {problem, root_cause, resolution, pr_url}
  ("team", <team_id>, "episodic")                     mirrored when the team enables shared_episodic
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime

from langgraph.store.base import BaseStore

from twin.config import TeamProfile, TwinProfile
from twin.domain import Episode


@dataclass
class Recall:
    text: str
    score: float
    namespace: tuple[str, ...]


def semantic_ns(twin: TwinProfile, scope: str = "global") -> tuple[str, ...]:
    return ("twin", twin.id, "semantic", scope)


def team_semantic_ns(team_id: str, scope: str = "global") -> tuple[str, ...]:
    return ("team", team_id, "semantic", scope)


class LongTermMemory:
    def __init__(self, store: BaseStore):
        self.store = store

    async def remember(self, twin: TwinProfile, fact: str, *, scope: str = "global", team: bool = False,
                       source: str = "self_dm") -> str:
        key = uuid.uuid4().hex
        ns = team_semantic_ns(twin.team, scope) if team and twin.team else semantic_ns(twin, scope)
        await self.store.aput(ns, key, {"text": fact, "source": source, "author": twin.id,
                                        "at": datetime.now(UTC).isoformat()})
        return key

    async def record_episode(self, twin: TwinProfile, team: TeamProfile | None, ep: Episode,
                             thread_id: str) -> str:
        key = uuid.uuid4().hex
        text = f"Problem: {ep.problem}\nRoot cause: {ep.root_cause}\nResolution: {ep.resolution}"
        if ep.pr_url:
            text += f"\nPR: {ep.pr_url}"
        value = {"text": text, **ep.model_dump(), "thread_id": thread_id, "author": twin.id,
                 "at": datetime.now(UTC).isoformat()}
        await self.store.aput(("twin", twin.id, "episodic"), key, value)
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

    async def recall_semantic(self, twin: TwinProfile, query: str) -> list[Recall]:
        r = twin.retrieval
        prefixes = [("twin", twin.id, "semantic")] + ([("team", twin.team, "semantic")] if twin.team else [])
        return await self._search(prefixes, query, r.semantic_k, r.semantic_min_score)

    async def recall_episodic(self, twin: TwinProfile, team: TeamProfile | None, query: str) -> list[Recall]:
        r = twin.retrieval
        prefixes = [("twin", twin.id, "episodic")]
        if team and team.shared_episodic:
            prefixes.append(("team", team.id, "episodic"))
        return await self._search(prefixes, query, r.episodic_k, r.episodic_min_score)
