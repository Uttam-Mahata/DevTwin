"""LLM plugin protocol used by the control plane for triage, summarisation and distillation.

``task`` is a stable label ("triage", "summarize", "quick_reply", "distill_episode") so cheap or
rule-based providers can specialise, and so routing (e.g. a small model for triage) can be added
per task without touching graph code.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any

from devtwin.config import Settings


class LLM(ABC):
    def __init__(self, settings: Settings, options: dict[str, Any]):
        self.settings = settings
        self.options = options

    @abstractmethod
    async def structured(self, task: str, system: str, prompt: str, schema: dict[str, Any],
                         *, token_file: str = "") -> dict[str, Any]:
        """Return a dict matching ``schema``."""
