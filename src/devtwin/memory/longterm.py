"""Long-term memory tiers on a LangGraph ``BaseStore`` (PostgresStore + pgvector in prod).

Namespaces are scoped per devtwin, with an optional team tier shared by every devtwin in the team:

  ("devtwin", <devtwin_id>, "semantic", <repo_or_global>)   personal facts, ownership, style rules
  ("team", <team_id>, "semantic", <repo_or_global>)   team-wide facts (shared across devtwins)
  ("devtwin", <devtwin_id>, "episodic")                     distilled {problem, root_cause, resolution, pr_url}
  ("team", <team_id>, "episodic")                     mirrored when the team enables shared_episodic
  ("devtwin", <devtwin_id>, "tasks")                        completed task records keyed by thread_id
  ("team", <team_id>, "tasks")                        mirrored when the team enables shared_episodic

Postgres 17 + pgvector 0.8+ features:
- Pass ``configure_pgvector_session`` as ``AsyncConnectionPool(..., configure=configure_pgvector_session)``
  to enable ``hnsw.iterative_scan = 'relaxed_order'`` for filtered namespace queries.
- Use ``pgvector_halfvec_index_sql`` to build compact ``halfvec`` HNSW indexes (~50% memory reduction
  for 1536/3072-dim embeddings).
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from langgraph.store.base import BaseStore

from devtwin.config import DevTwinProfile, TeamProfile
from devtwin.domain import Episode, TaskRecord

RRF_K = 60
_LEXICAL_SCORE_CAP = 0.82
_STOPWORDS = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from",
    "has", "have", "how", "i", "in", "is", "it", "of", "on", "or", "that", "the", "this",
    "to", "was", "we", "what", "when", "where", "which", "who", "why", "with", "you",
})
_TOKEN_RE = re.compile(r"#?\b[a-z0-9][a-z0-9_./:-]*[a-z0-9]\b|#?\b[a-z0-9]+\b")
_IDENT_CHAR_RE = re.compile(r"[0-9_./:#-]")


@dataclass
class Recall:
    text: str
    score: float
    namespace: tuple[str, ...]


async def configure_pgvector_session(conn: Any) -> None:
    """Configure a Postgres/pgvector 0.8+ connection for filtered HNSW iterative scans.

    Intended for ``psycopg_pool.AsyncConnectionPool(..., configure=configure_pgvector_session)``.
    Safe on older pgvector versions where ``hnsw.iterative_scan`` is unrecognized.
    """
    try:
        await conn.execute("SET hnsw.iterative_scan = 'relaxed_order'")
    except Exception:
        pass


def pgvector_halfvec_index_sql(
    table: str = "store_vectors",
    column: str = "embedding",
    dims: int = 1536,
    index_name: str = "store_vectors_embedding_halfvec_idx",
) -> str:
    """Return DDL for a pgvector 0.8+ ``halfvec`` HNSW cosine index (~50% smaller than ``vector``)."""
    return (
        f"CREATE INDEX IF NOT EXISTS {index_name} ON {table} "
        f"USING hnsw (({column}::halfvec({dims})) halfvec_cosine_ops);"
    )


def _extract_tokens(text: str) -> dict[str, float]:
    """Extract weighted lexical tokens, boosting exact identifiers (PRs, error codes, repo/service names)."""
    weights: dict[str, float] = {}
    for raw in _TOKEN_RE.findall(text.lower()):
        if raw in _STOPWORDS:
            continue
        is_ident = bool(_IDENT_CHAR_RE.search(raw))
        if not is_ident and len(raw) < 2:
            continue
        weight = 2.0 if is_ident else 1.0
        if weights.get(raw, 0.0) < weight:
            weights[raw] = weight
        # Also index sub-parts of compound identifiers (e.g. "billing-api" -> "billing", "api"; "#418" -> "418")
        if is_ident:
            for part in re.split(r"[_./:#-]+", raw):
                if not part or part in _STOPWORDS:
                    continue
                if len(part) >= 2 or part.isdigit():
                    sub_w = 1.5 if part.isdigit() else 0.75
                    if weights.get(part, 0.0) < sub_w:
                        weights[part] = sub_w
    return weights


def _lexical_score(query_tokens: dict[str, float], doc_text: str) -> float:
    if not query_tokens or not doc_text:
        return 0.0
    doc_tokens = _extract_tokens(doc_text)
    if not doc_tokens:
        return 0.0
    total_w = sum(query_tokens.values())
    if total_w <= 0:
        return 0.0
    matched_w = sum(w for tok, w in query_tokens.items() if tok in doc_tokens)
    return matched_w / total_w


def semantic_ns(devtwin: DevTwinProfile, scope: str = "global") -> tuple[str, ...]:
    return ("devtwin", devtwin.id, "semantic", scope)


def team_semantic_ns(team_id: str, scope: str = "global") -> tuple[str, ...]:
    return ("team", team_id, "semantic", scope)


class LongTermMemory:
    def __init__(self, store: BaseStore, settings: dict[str, Any] | None = None):
        self.store = store
        self.settings = settings or {}

    async def remember(self, devtwin: DevTwinProfile, fact: str, *, scope: str = "global", team: bool = False,
                       source: str = "self_dm") -> str:
        key = uuid.uuid4().hex
        ns = team_semantic_ns(devtwin.team, scope) if team and devtwin.team else semantic_ns(devtwin, scope)
        await self.store.aput(ns, key, {"text": fact, "source": source, "author": devtwin.id,
                                        "at": datetime.now(UTC).isoformat()})
        return key

    async def remember_facts(
        self,
        devtwin: DevTwinProfile,
        facts: list[str],
        *,
        scope: str = "global",
        source: str = "task",
    ) -> list[str]:
        cleaned: list[str] = []
        seen_in_batch: set[str] = set()
        for raw in facts:
            fact = str(raw).strip()
            if not fact or fact in seen_in_batch:
                continue
            seen_in_batch.add(fact)
            cleaned.append(fact)
        if not cleaned:
            return []

        ns = semantic_ns(devtwin, scope)
        try:
            existing_items = await self.store.asearch(ns, limit=500)
        except TypeError:
            existing_items = []
        existing = {
            str(it.value.get("text", "")).strip()
            for it in existing_items
            if isinstance(it.value, dict) and it.value.get("text")
        }

        keys: list[str] = []
        for fact in cleaned:
            if fact in existing:
                continue
            key = await self.remember(devtwin, fact, scope=scope, team=False, source=source)
            existing.add(fact)
            keys.append(key)
        return keys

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

    async def record_task(self, devtwin: DevTwinProfile, team: TeamProfile | None, record: TaskRecord) -> str:
        key = record.thread_id
        parts = [
            f"[{record.completed_at}] Task {record.thread_id} ({record.intent}, outcome={record.outcome})",
            f"Source: {record.source}:{record.target}" + (f" from {record.sender}" if record.sender else ""),
        ]
        if record.repo:
            parts.append(f"Repo: {record.repo}")
        if record.request_summary:
            parts.append(f"Request: {record.request_summary}")
        if record.problem:
            parts.append(f"Problem: {record.problem}")
        if record.root_cause:
            parts.append(f"Root cause: {record.root_cause}")
        if record.resolution:
            parts.append(f"Resolution: {record.resolution}")
        if record.pr_url:
            parts.append(f"PR: {record.pr_url}")
        if record.diff_stat:
            parts.append(f"Diff: {record.diff_stat}")
        if record.reply_summary:
            parts.append(f"Reply: {record.reply_summary}")
        text = "\n".join(parts)
        value = {
            "text": text,
            **record.model_dump(),
            "author": devtwin.id,
            "at": record.completed_at,
        }
        await self.store.aput(("devtwin", devtwin.id, "tasks"), key, value)
        if team and team.shared_episodic:
            await self.store.aput(("team", team.id, "tasks"), key, value)
        return key

    async def list_recent_tasks(
        self, devtwin: DevTwinProfile, team: TeamProfile | None, limit: int = 10
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        prefixes = [("devtwin", devtwin.id, "tasks")]
        if team and team.shared_episodic:
            prefixes.append(("team", team.id, "tasks"))

        by_thread: dict[str, dict[str, Any]] = {}
        fetch_limit = max(limit * 5, 50)
        for prefix in prefixes:
            try:
                items = await self.store.asearch(prefix, limit=fetch_limit)
            except TypeError:
                items = []
            for item in items:
                if not isinstance(item.value, dict):
                    continue
                val = dict(item.value)
                tid = str(val.get("thread_id") or item.key)
                prev = by_thread.get(tid)
                if prev is None or str(val.get("completed_at", "")) > str(prev.get("completed_at", "")):
                    by_thread[tid] = val

        ordered = sorted(
            by_thread.values(),
            key=lambda v: str(v.get("completed_at") or v.get("at") or ""),
            reverse=True,
        )
        return ordered[:limit]

    async def _search(self, prefixes: list[tuple[str, ...]], query: str, k: int, min_score: float) -> list[Recall]:
        if k <= 0:
            return []

        query_tokens = _extract_tokens(query)
        sem_limit = max(k * 3, 1)
        lex_limit = max(k * 10, 50)

        # Deduplicate candidates by text: text -> (sem_score, lex_score, namespace)
        candidates: dict[str, tuple[float, float, tuple[str, ...]]] = {}

        for p in prefixes:
            sem_items = await self.store.asearch(p, query=query, limit=sem_limit)
            for item in sem_items:
                text = str(item.value.get("text", ""))
                if not text:
                    continue
                sem_score = float(item.score) if item.score is not None else 0.0
                lex_score = _lexical_score(query_tokens, text)
                prev = candidates.get(text)
                if prev is None or sem_score > prev[0]:
                    candidates[text] = (sem_score, max(lex_score, prev[1] if prev else 0.0), tuple(item.namespace))

            if query_tokens:
                try:
                    lex_items = await self.store.asearch(p, limit=lex_limit)
                except TypeError:
                    lex_items = []
                for item in lex_items:
                    text = str(item.value.get("text", ""))
                    if not text or text in candidates:
                        continue
                    lex_score = _lexical_score(query_tokens, text)
                    if lex_score > 0.0:
                        candidates[text] = (0.0, lex_score, tuple(item.namespace))

        if not candidates:
            return []

        sem_ranked = sorted(
            ((text, vals[0]) for text, vals in candidates.items() if vals[0] > 0.0),
            key=lambda kv: -kv[1],
        )
        lex_ranked = sorted(
            ((text, vals[1]) for text, vals in candidates.items() if vals[1] > 0.0),
            key=lambda kv: -kv[1],
        )
        sem_ranks = {text: rank for rank, (text, _) in enumerate(sem_ranked, start=1)}
        lex_ranks = {text: rank for rank, (text, _) in enumerate(lex_ranked, start=1)}

        fused: list[tuple[float, Recall]] = []
        for text, (sem_score, lex_score, ns) in candidates.items():
            # Preserve calibrated semantic similarity while allowing exact lexical matches to pass
            # retrieval thresholds without inflating past Phase-3 autonomy_min_score (0.85).
            calibrated = max(sem_score, lex_score * _LEXICAL_SCORE_CAP)
            if calibrated < min_score:
                continue
            rrf = (1.0 / (RRF_K + sem_ranks[text]) if text in sem_ranks else 0.0) + (
                1.0 / (RRF_K + lex_ranks[text]) if text in lex_ranks else 0.0
            )
            fused.append((rrf, Recall(text, calibrated, ns)))

        fused.sort(key=lambda pair: (-pair[0], -pair[1].score))
        return [recall for _, recall in fused[:k]]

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

    async def recall_tasks(self, devtwin: DevTwinProfile, team: TeamProfile | None, query: str) -> list[Recall]:
        r = devtwin.retrieval
        prefixes = [("devtwin", devtwin.id, "tasks")]
        if team and team.shared_episodic:
            prefixes.append(("team", team.id, "tasks"))
        matched = await self._search(prefixes, query, r.task_k, 0.0)
        recent = await self.list_recent_tasks(devtwin, team, limit=r.recent_tasks_k)

        merged: list[Recall] = list(matched)
        seen_texts = {m.text for m in merged}
        default_ns = ("devtwin", devtwin.id, "tasks")
        for rec in recent:
            text = str(rec.get("text") or "")
            if not text or text in seen_texts:
                continue
            seen_texts.add(text)
            merged.append(Recall(text, 0.0, default_ns))
        return merged
