"""HTTP utilities for first-party cloud providers. Credentials stay on the orchestrator."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import httpx

from devtwin.domain import ConversationKind, InboundEvent, thread_key
from devtwin.providers.base import ChannelProvider

log = logging.getLogger(__name__)

_RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
_client: httpx.AsyncClient | None = None


def get_client() -> httpx.AsyncClient:
    """Return a process-wide pooled ``httpx.AsyncClient`` (recreated if closed)."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(25.0, connect=10.0),
            limits=httpx.Limits(max_connections=100, max_keepalive_connections=20),
        )
    return _client


async def close_client() -> None:
    """Close the shared HTTP client (called on graceful shutdown)."""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


def secret(settings: dict, key: str = "token_file") -> str:
    value = Path(settings[key]).expanduser().read_text().strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"Invalid credential file for {key}")
    return value


def _retry_delay(attempt: int, base_delay: float, retry_after: str | None = None) -> float:
    if retry_after:
        try:
            return min(float(retry_after), 30.0)
        except ValueError:
            pass
    return min(base_delay * (2**attempt), 30.0)


async def request(
    method: str,
    url: str,
    *,
    retries: int = 3,
    base_delay: float = 0.5,
    **kwargs: Any,
) -> Any:
    """Issue an HTTP request over the shared pooled client with bounded backoff on 429/5xx/transport errors."""
    client = get_client()
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            response = await client.request(method, url, **kwargs)
            if response.status_code in _RETRYABLE_STATUS and attempt < retries:
                delay = _retry_delay(attempt, base_delay, response.headers.get("retry-after"))
                log.warning("HTTP %s %s returned %d; retrying in %.2fs", method, url, response.status_code, delay)
                await asyncio.sleep(delay)
                continue
            response.raise_for_status()
            return response.json()
        except httpx.TransportError as exc:
            last_exc = exc
            if attempt >= retries:
                raise
            delay = _retry_delay(attempt, base_delay)
            log.warning("HTTP %s %s transport error (%s); retrying in %.2fs", method, url, type(exc).__name__, delay)
            await asyncio.sleep(delay)
    assert last_exc is not None  # pragma: no cover
    raise last_exc


class CloudChannel(ChannelProvider):
    def event(self, kind: ConversationKind, sender: str, text: str, target: str,
              ref: str, delivery: str, *, owner: bool = False) -> list[InboundEvent]:
        if not sender or not text.strip() or not target or not delivery:
            return []
        digest = hashlib.sha256(json.dumps([self.ctx.instance, target, ref]).encode()).hexdigest()
        return [InboundEvent(
            event_id=delivery, devtwin_id=self.devtwin.id, provider=self.ctx.instance,
            thread_id=thread_key(self.devtwin.id, self.name, digest[:24]), conversation=kind,
            sender_id=self.devtwin.owner_email if owner else f"{self.name}:{sender}",
            target=target, reply_ref=ref, text=text, mentions_owner=True,
        )]


class SignedChannel(CloudChannel):
    signature_header = "x-hub-signature-256"

    def verify(self, headers, raw: bytes) -> bool:
        key = secret(self.settings, "webhook_secret_file")
        expected = "sha256=" + hmac.digest(key.encode(), raw, "sha256").hex()
        return hmac.compare_digest(expected.encode(), headers.get(self.signature_header, "").encode())

    def verify_webhook(self, headers: Mapping[str, str], raw: bytes, fallback_secret: str = "") -> bool:
        try:
            return self.verify(headers, raw)
        except (KeyError, ValueError, OSError):
            return False

    def challenge(self, body: dict) -> dict | None:
        return None
