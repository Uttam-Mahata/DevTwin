"""HTTP utilities for first-party cloud providers. Credentials stay on the orchestrator."""
from __future__ import annotations

import hashlib
import hmac
import json
from pathlib import Path
from typing import Any

import httpx

from devtwin.domain import ConversationKind, InboundEvent, thread_key
from devtwin.providers.base import ChannelProvider


def secret(settings: dict, key: str = "token_file") -> str:
    value = Path(settings[key]).expanduser().read_text().strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError(f"Invalid credential file for {key}")
    return value


async def request(method: str, url: str, **kwargs) -> Any:
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.request(method, url, **kwargs)
        response.raise_for_status()
        return response.json()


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

    def challenge(self, body: dict) -> dict | None:
        return None
