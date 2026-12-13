"""Structured JSON audit log to stdout, correlated by devtwin_id / thread_id / claude_session_id."""

from __future__ import annotations

import json
import logging
import re
import sys
from datetime import UTC, datetime
from typing import Any

_logger = logging.getLogger("devtwin.audit")


def setup_logging(level: str = "INFO") -> None:
    logging.basicConfig(level=level, stream=sys.stderr, format="%(levelname)s %(name)s: %(message)s")


_SECRET_WORDS = {"token", "secret", "password", "pat", "authorization", "apikey", "key", "credential", "credentials"}


def _is_secret(key: str) -> bool:
    # whole-word match on snake/kebab/camel parts, so "path" or "keyboard" are not redacted
    parts = re.split(r"[_\-.]|(?<=[a-z])(?=[A-Z])", key)
    return any(p.lower() in _SECRET_WORDS for p in parts)


def _scrub(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {k: ("<redacted>" if _is_secret(k) else _scrub(v)) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def audit(event: str, **fields: Any) -> None:
    rec = {"ts": datetime.now(UTC).isoformat(), "kind": "audit", "event": event, **_scrub(fields)}
    sys.stdout.write(json.dumps(rec, default=str) + "\n")
    sys.stdout.flush()
