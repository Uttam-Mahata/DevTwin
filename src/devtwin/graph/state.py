from __future__ import annotations

from typing import Annotated, Any, Literal, NotRequired, TypedDict

from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class DevTwinState(TypedDict):
    # Routing & identity
    devtwin_id: str
    thread_id: str
    source: str                         # channel instance name (gchat, azdo, slack, ...)
    conversation: str                   # domain.ConversationKind
    target_space_or_repo: str
    reply_thread_key: str
    sender_email: str
    event_id: str
    inbound: NotRequired[dict[str, Any] | None]   # raw InboundEvent for the current turn

    # Short-term memory (checkpointed)
    messages: Annotated[list[AnyMessage], add_messages]
    rolling_summary: NotRequired[str]
    claude_session_id: NotRequired[str | None]

    # Long-term RAG context (refreshed per turn)
    semantic_memories: NotRequired[list[str]]
    episodic_memories: NotRequired[list[str]]
    task_memories: NotRequired[list[str]]
    top_semantic_score: NotRequired[float]

    # Execution & governance artifacts
    intent: NotRequired[Literal["ignore", "quick_reply", "deep_engineering"]]
    risk_level: NotRequired[Literal["low", "medium", "high"]]
    repo: NotRequired[str | None]
    worktree_path: NotRequired[str | None]
    git_diff_stat: NotRequired[str | None]
    draft_reply: NotRequired[str | None]
    proposed_actions: NotRequired[list[dict[str, Any]]]
    episode: NotRequired[dict[str, Any] | None]
    learned_facts: NotRequired[list[str]]
    gate: NotRequired[Literal["bypass", "interrupt"]]
    approval: NotRequired[dict[str, Any] | None]
    cost_usd: NotRequired[float]
    outcome: NotRequired[str]
    sanitizer_findings: NotRequired[list[str]]
