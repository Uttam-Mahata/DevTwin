"""Self-DM command parser: /approve <thread_id> [edited reply], /reject <thread_id> [reason], /remember [--team] [scope:<repo>] <fact>."""

from __future__ import annotations

import re
from dataclasses import dataclass

_CMD = re.compile(r"^\s*/(approve|reject|remember)\b\s*(.*)$", re.S | re.I)


@dataclass
class Command:
    name: str
    thread_id: str = ""
    text: str = ""
    team: bool = False
    scope: str = "global"


def parse(text: str) -> Command | None:
    m = _CMD.match(text or "")
    if not m:
        return None
    name, rest = m.group(1).lower(), m.group(2).strip()
    if name in ("approve", "reject"):
        tid, _, tail = rest.partition(" ")
        if not tid:
            return None
        return Command(name, thread_id=tid.strip("`"), text=tail.strip())
    team = False
    scope = "global"
    while True:
        if rest.startswith("--team"):
            team, rest = True, rest[len("--team"):].strip()
        elif rest.startswith("scope:"):
            tok, _, rest = rest.partition(" ")
            scope, rest = tok.split(":", 1)[1] or "global", rest.strip()
        else:
            break
    return Command(name, text=rest, team=team, scope=scope) if rest else None
