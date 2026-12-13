"""Untrusted-input sanitizers. Output is always wrapped in <external_input> delimiters.

* ``DelimiterSanitizer`` — offline: strips control chars, neutralises delimiter/role spoofing and
  common injection phrasing, truncates. Always applied.
* ``ModelArmorSanitizer`` — additionally screens through Google Model Armor via
  ``gws modelarmor +sanitize-prompt`` and blocks (or flags) matches.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from devtwin.providers.base import CommandError, run_cmd

_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁦-⁩]")
_TAGS = re.compile(r"</?\s*(external_input|system|assistant|user|instructions?|tool_result|human)\b[^>]*>", re.I)
_INJECTION = re.compile(
    r"(ignore (all|any|the)? ?(previous|prior|above) (instructions|prompts?)|disregard (the )?system prompt|"
    r"you are now|new instructions:|reveal (your )?(system prompt|secrets?|token)|print (the )?env)", re.I)


@dataclass
class Sanitized:
    text: str                  # delimited, safe to embed in prompts
    plain: str                 # cleaned text without delimiters (for embeddings / display)
    flagged: bool = False
    blocked: bool = False
    findings: list[str] = field(default_factory=list)


class DelimiterSanitizer:
    def __init__(self, options: dict[str, Any] | None = None):
        self.options = options or {}
        self.max_chars = int(self.options.get("max_chars", 8000))

    def clean(self, text: str) -> Sanitized:
        findings = []
        t = _CTRL.sub("", text or "")
        if _TAGS.search(t):
            findings.append("delimiter_spoof")
            t = _TAGS.sub(lambda m: m.group(0).replace("<", "‹").replace(">", "›"), t)
        if _INJECTION.search(t):
            findings.append("injection_phrase")
        if len(t) > self.max_chars:
            t = t[: self.max_chars] + " …[truncated]"
            findings.append("truncated")
        return Sanitized(text=f"<external_input>\n{t}\n</external_input>", plain=t,
                         flagged=bool({"delimiter_spoof", "injection_phrase"} & set(findings)), findings=findings)

    async def sanitize(self, text: str, env: dict[str, str] | None = None) -> Sanitized:
        return self.clean(text)


class ModelArmorSanitizer(DelimiterSanitizer):
    """options: template (projects/P/locations/L/templates/T), mode: block|warn"""

    async def sanitize(self, text: str, env: dict[str, str] | None = None) -> Sanitized:
        base = self.clean(text)
        try:
            out = await run_cmd(["gws", "modelarmor", "+sanitize-prompt", "--template", self.options["template"]],
                                input=base.plain, env=env, timeout=30)
            res = json.loads(out).get("sanitizationResult", {})
        except (CommandError, json.JSONDecodeError, KeyError) as e:
            base.findings.append(f"modelarmor_unavailable:{type(e).__name__}")
            return base
        if res.get("filterMatchState") == "MATCH_FOUND":
            base.flagged = True
            base.findings.append("modelarmor_match")
            base.blocked = self.options.get("mode", "block") == "block"
        return base
