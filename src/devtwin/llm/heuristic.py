"""Deterministic, offline LLM stand-in for tests and dry runs. Never calls a network."""

from __future__ import annotations

import re

from devtwin.llm.base import LLM

_ENGINEERING = re.compile(
    r"\b(bug|fix|error|exception|stack ?trace|crash|failing|broken|repro|PR|pull request|implement|refactor|"
    r"test(s)? fail|regression|patch)\b", re.I)
_QUESTION = re.compile(r"\?|\b(what|when|where|who|how|status|eta|which)\b", re.I)


class HeuristicLLM(LLM):
    async def structured(self, task, system, prompt, schema, *, token_file=""):
        text = prompt.split("<external_input>")[-1].split("</external_input>")[0] if "<external_input>" in prompt \
            else prompt
        if task == "triage":
            directed = "directed_at_owner: true" in prompt
            if not directed:
                return {"intent": "ignore", "risk_level": "low", "reason": "not directed at owner"}
            if _ENGINEERING.search(text):
                return {"intent": "deep_engineering", "risk_level": "medium", "reason": "engineering keywords"}
            if _QUESTION.search(text):
                return {"intent": "quick_reply", "risk_level": "low", "reason": "question"}
            return {"intent": "ignore", "risk_level": "low", "reason": "no actionable request"}
        if task == "summarize":
            return {"summary": " | ".join(line[:120] for line in text.strip().splitlines()[-20:])}
        if task == "quick_reply":
            ctx = re.findall(r"^- (.+)$", prompt, re.M)
            return {"reply": ("Based on what I know: " + ctx[0]) if ctx else "Let me check and get back to you.",
                    "confidence": 0.9 if ctx else 0.3}
        if task == "distill_episode":
            return {"problem": text.strip()[:300], "root_cause": "", "resolution": ""}
        raise ValueError(f"heuristic LLM has no task {task!r}")
