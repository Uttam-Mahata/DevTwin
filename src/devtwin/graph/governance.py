"""Deterministic HITL gate policy. Pure function: no LLM is consulted to decide whether to ask a human.

Phase 1  every outbound action requires /approve.
Phase 2  + low-risk read-only replies in 1:1 DMs with known teammates
         + draft PRs (risk <= medium) when the reply announcing them goes to such a DM.
Phase 3  + quick replies in whitelisted spaces when RAG similarity >= autonomy_min_score (with footer).
Always gated: high risk, work-item mutations, sanitizer-flagged input, and replies in public places
(other than phase-3 whitelisted spaces).

A reply and its proposed actions are approved as one bundle.
"""

from __future__ import annotations

from dataclasses import dataclass

from devtwin.config import DevTwinProfile
from devtwin.domain import ActionKind, ConversationKind, Risk


@dataclass
class GateDecision:
    gate: str            # "bypass" | "interrupt"
    reason: str
    footer: str = ""


def decide(profile: DevTwinProfile, *, intent: str, risk: str, conversation: str, sender: str, target: str,
           actions: list[dict], top_score: float, flagged: bool, embedder_provider: str = "") -> GateDecision:
    g = profile.governance
    r = Risk(risk)
    kinds = {ActionKind(a["kind"]) for a in actions}
    conv = ConversationKind(conversation)
    trusted_dm = conv == ConversationKind.DIRECT and sender.lower() in {t.lower() for t in g.known_teammates}

    if g.rollout_phase == 1:
        return GateDecision("interrupt", "phase 1: supervised mode")
    if flagged:
        return GateDecision("interrupt", "input flagged by sanitizer")
    if r == Risk.HIGH:
        return GateDecision("interrupt", "high risk")
    if ActionKind.UPDATE_WORK_ITEM in kinds:
        return GateDecision("interrupt", "work item mutation")
    if ActionKind.CREATE_PR in kinds:
        if trusted_dm:
            return GateDecision("bypass", "phase >= 2: draft PR announced in a trusted DM")
        return GateDecision("interrupt", "PR announcement outside a trusted DM")
    if intent != "quick_reply" or r != Risk.LOW:
        return GateDecision("interrupt", "only low-risk quick replies may be autonomous")
    if trusted_dm:
        return GateDecision("bypass", "phase >= 2: low-risk DM reply")
    if g.rollout_phase >= 3 and conv == ConversationKind.GROUP and target in g.autonomous_spaces:
        if embedder_provider == "hashing":
            return GateDecision("interrupt", "phase 3 requires a semantic embedder")
        if top_score >= g.autonomy_min_score:
            return GateDecision("bypass", "phase 3: whitelisted space, high-confidence RAG", g.auto_footer)
    return GateDecision("interrupt", "reply requires approval")
