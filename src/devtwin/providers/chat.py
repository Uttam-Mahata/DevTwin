"""Slack Events API and Microsoft Graph delegated Teams chats."""
from __future__ import annotations

import asyncio
import hmac
import logging
import re
import time
from datetime import UTC, datetime
from html import unescape
from urllib.parse import quote

import httpx

from devtwin.domain import ConversationKind, OutboundMessage
from devtwin.providers.rest import CloudChannel, SignedChannel, request, secret


class Chat:
    def message(self, sender, target, text, ref, delivery, direct):
        if not sender or sender == self.settings["bot_id"]:
            return []
        if target == self.devtwin.self_dm_target and self.ctx.instance == self.devtwin.command_channel:
            if not direct or sender != self.settings["owner_id"]:
                return []
            # Both clients reserve slash commands. Accept plain approval commands in owner DMs.
            text = re.sub(r"^(approve|reject|remember)\b", r"/\1", text.strip(), flags=re.I)
            return self.event(ConversationKind.SELF, sender, text, target, ref, delivery, owner=True)
        if target not in self.settings.get("chat_ids", []):
            return []
        kind = ConversationKind.DIRECT if direct else ConversationKind.GROUP
        return self.event(kind, sender, text, target, ref, delivery)


class SlackChannel(Chat, SignedChannel):
    name = "slack"

    def verify(self, headers, raw):
        stamp = headers.get("x-slack-request-timestamp", "")
        if not re.fullmatch(r"[0-9]{1,12}", stamp) or abs(time.time() - int(stamp)) > 300:
            return False
        payload = b"v0:" + stamp.encode() + b":" + raw
        key = secret(self.settings, "webhook_secret_file")
        expected = "v0=" + hmac.digest(key.encode(), payload, "sha256").hex()
        return hmac.compare_digest(expected.encode(), headers.get("x-slack-signature", "").encode())

    def challenge(self, body):
        if body.get("type") == "url_verification":
            return {"challenge": body["challenge"]}
        return None

    def parse_webhook(self, headers, body):
        e = body.get("event", {})
        if body.get("team_id") != self.settings["team_id"] or e.get("bot_id") or e.get("subtype"):
            return []
        direct = e.get("channel_type") == "im"
        if e.get("type") != ("message" if direct else "app_mention"):
            return []
        return self.message(e.get("user"), e["channel"], e.get("text", ""),
                            e.get("thread_ts") or e["ts"], body["event_id"], direct)

    async def send(self, msg: OutboundMessage):
        data = {"channel": msg.target, "text": msg.text, "unfurl_links": False, "unfurl_media": False}
        if msg.reply_ref:
            data["thread_ts"] = msg.reply_ref
        result = await request("POST", "https://slack.com/api/chat.postMessage", json=data,
                               headers={"Authorization": "Bearer " + secret(self.settings)})
        if not result.get("ok"):
            raise RuntimeError(f"Slack delivery failed: {result.get('error')}")
        return {"id": result["ts"]}


class TeamsChannel(Chat, CloudChannel):
    name = "teams"

    def url(self, chat):
        return f"https://graph.microsoft.com/v1.0/chats/{quote(chat, safe='')}/messages"

    def headers(self):
        return {"Authorization": "Bearer " + secret(self.settings)}

    async def poll(self, chat, since):
        url = self.url(chat)
        params = {"$orderby": "lastModifiedDateTime desc", "$top": 50,
                  "$filter": f"lastModifiedDateTime gt {since}"}
        items = []
        while url:
            page = await request("GET", url, headers=self.headers(), params=params)
            items.extend(page["value"])
            url = page.get("@odata.nextLink")
            if url and not url.startswith("https://graph.microsoft.com/"):
                raise ValueError("Unexpected Graph pagination host")
            params = None
        for item in reversed(items):
            if item.get("messageType") != "message" or item.get("deletedDateTime"):
                continue
            sender = ((item.get("from") or {}).get("user") or {}).get("id")
            body = item["body"]
            text = body["content"]
            if body["contentType"] == "html":
                text = unescape(re.sub("<[^>]+>", "", text))
            for event in self.message(sender, chat, text, "", f"{chat}:{item['id']}",
                                      chat in self.settings.get("direct_chat_ids", [])):
                yield event

    async def events(self):
        chats = set(self.settings.get("chat_ids", []))
        if self.ctx.instance == self.devtwin.command_channel:
            chats.add(self.devtwin.self_dm_target)
        now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
        cursors: dict[str, str] = {}
        for chat in chats:
            saved = await self._load_cursor(chat)
            cursors[chat] = saved or now_iso
        while True:
            for chat in chats:
                start = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                try:
                    async for event in self.poll(chat, cursors[chat]):
                        yield event
                    cursors[chat] = start
                    await self._save_cursor(chat, start)
                except httpx.HTTPError as error:
                    logging.getLogger(__name__).warning("Teams poll failed: %s", type(error).__name__)
            await asyncio.sleep(max(5, self.settings.get("poll_seconds", 30)))

    async def send(self, msg: OutboundMessage):
        result = await request("POST", self.url(msg.target), headers=self.headers(),
                               json={"body": {"contentType": "text", "content": msg.text}})
        return {"id": result["id"]}
