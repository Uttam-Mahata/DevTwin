"""Provider-neutral domain types.

Every provider (Google Chat, Azure DevOps, Slack, GitHub, ...) translates its native payloads
into these types, so the graph never sees provider-specific shapes.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field


class Intent(StrEnum):
    IGNORE = "ignore"
    QUICK_REPLY = "quick_reply"
    DEEP_ENGINEERING = "deep_engineering"


class Risk(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"

    @property
    def rank(self) -> int:
        return {"low": 0, "medium": 1, "high": 2}[self.value]

    @classmethod
    def max(cls, *risks: Risk | str | None) -> Risk:
        vals = [cls(r) for r in risks if r]
        return max(vals, key=lambda r: r.rank) if vals else cls.HIGH


class ConversationKind(StrEnum):
    DIRECT = "direct"        # 1:1 DM with a human
    GROUP = "group"          # multi-person space / channel
    SELF = "self"            # the devtwin owner's own self-DM (command channel)
    WORK_ITEM = "work_item"
    PULL_REQUEST = "pull_request"


def thread_key(devtwin_id: str, provider: str, *parts: str) -> str:
    """Deterministic, devtwin-namespaced thread id.

    Single-provider form matches the design doc (``gchat_<sha24>``) and is prefixed with the devtwin id
    so several devtwins can share one checkpointer / store without colliding.
    """
    if provider == "gchat":
        digest = hashlib.sha256(":".join(parts).encode()).hexdigest()[:24]
        local = f"gchat_{digest}"
    else:
        local = "_".join([provider, *parts])
    return f"{devtwin_id}.{local}"


def split_thread_key(thread_id: str) -> tuple[str, str]:
    devtwin_id, _, local = thread_id.partition(".")
    return devtwin_id, local


class InboundEvent(BaseModel):
    """A normalized inbound message / notification."""

    event_id: str
    devtwin_id: str
    provider: str                        # registry name of the channel provider
    thread_id: str
    conversation: ConversationKind
    target: str                          # space name, repo id, project ... (where replies go)
    reply_ref: str = ""                  # provider thread handle used for threaded replies
    sender_id: str
    sender_display: str = ""
    text: str
    mentions_owner: bool = False
    received_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    raw: dict[str, Any] = Field(default_factory=dict)


class OutboundMessage(BaseModel):
    provider: str
    target: str
    reply_ref: str = ""
    text: str
    thread_id: str = ""


class ActionKind(StrEnum):
    REPLY = "reply"
    CREATE_PR = "create_pr"
    UPDATE_WORK_ITEM = "update_work_item"


class ProposedAction(BaseModel):
    """A side effect the worker *proposes*; only egress executes it after governance."""

    kind: ActionKind
    title: str = ""
    body: str = ""
    params: dict[str, Any] = Field(default_factory=dict)

    @property
    def is_write(self) -> bool:
        return self.kind != ActionKind.REPLY


class Episode(BaseModel):
    problem: str
    root_cause: str = ""
    resolution: str = ""
    pr_url: str = ""


class TaskRecord(BaseModel):
    thread_id: str
    devtwin_id: str
    intent: str
    source: str
    target: str
    repo: str = ""
    sender: str = ""
    request_summary: str = ""
    outcome: str = "sent"
    reply_summary: str = ""
    pr_url: str = ""
    diff_stat: str = ""
    problem: str = ""
    root_cause: str = ""
    resolution: str = ""
    completed_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
