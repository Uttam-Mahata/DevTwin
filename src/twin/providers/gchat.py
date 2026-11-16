"""Google Chat channel, acting strictly as the owner's *user* identity through the ``gws`` CLI.

Inbound: one supervised ``gws events +subscribe`` process per configured target, which prints one
CloudEvent per line: ``{"type","source","time","attributes","data":{"message":{...}}}``.
Outbound: ``gws chat spaces messages create`` (threaded replies) / ``gws chat +send``.

Per-twin credentials: set ``settings.config_dir`` so each twin's gws uses its own OAuth store
(``GOOGLE_WORKSPACE_CLI_CONFIG_DIR``).

Settings:
  config_dir:       writable gws config/cache dir for this twin (default ~/.config/gws)
  credentials_file: exported OAuth credentials (``gws auth export``) — preferred in Kubernetes
  gcp_project:      project for Pub/Sub resources
  subscriptions:    list of {target: //chat.googleapis.com/spaces/X} or {subscription: projects/p/subscriptions/s}
  event_types:      default ["google.workspace.chat.message.v1.created"]
  owner_user_ids:   ["users/123..."]; resolved from People API when omitted
  poll_interval:    seconds (default 5)
  renew_every_s:    how often to run ``gws events +renew --all`` (default 1800)
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import AsyncIterator
from typing import Any

from twin.audit import audit
from twin.domain import ConversationKind, InboundEvent, OutboundMessage, thread_key
from twin.providers.base import ChannelProvider, CommandError, run_cmd

log = logging.getLogger(__name__)

MESSAGE_CREATED = "google.workspace.chat.message.v1.created"


class GoogleChatChannel(ChannelProvider):
    name = "gchat"

    def __init__(self, ctx, settings):
        super().__init__(ctx, settings)
        self._space_cache: dict[str, str] = {}
        self._owner_ids: set[str] = set(settings.get("owner_user_ids", []))

    # ------------------------------------------------------------------ plumbing
    @property
    def env(self) -> dict[str, str]:
        env: dict[str, str] = {}
        if d := self.settings.get("config_dir"):
            env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = os.path.expanduser(d)
        if cf := self.settings.get("credentials_file"):  # output of `gws auth export` (read-only mount OK)
            env["GOOGLE_WORKSPACE_CLI_CREDENTIALS_FILE"] = os.path.expanduser(cf)
        if kb := self.settings.get("keyring_backend"):
            env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = kb
        return env

    async def gws(self, *args: str, params: dict | None = None, body: dict | None = None) -> Any:
        cmd = ["gws", *args]
        if params is not None:
            cmd += ["--params", json.dumps(params)]
        if body is not None:
            cmd += ["--json", json.dumps(body)]
        out = await run_cmd(cmd, env=self.env, timeout=60)
        return json.loads(out) if out.strip().startswith(("{", "[")) else out

    async def owner_ids(self) -> set[str]:
        if not self._owner_ids:
            me = await self.gws(
                "people", "people", "get", params={"resourceName": "people/me", "personFields": "emailAddresses"}
            )
            pid = str(me.get("resourceName", "")).removeprefix("people/")
            if pid:
                self._owner_ids.add(f"users/{pid}")
        return self._owner_ids

    async def space_type(self, space: str) -> str:
        if space not in self._space_cache:
            try:
                info = await self.gws("chat", "spaces", "get", params={"name": space})
                self._space_cache[space] = info.get("spaceType") or info.get("type", "SPACE")
            except CommandError as e:
                log.warning("spaces.get failed for %s: %s", space, e)
                self._space_cache[space] = "SPACE"
        return self._space_cache[space]

    # ------------------------------------------------------------------ inbound
    async def to_event(self, cloud_event: dict[str, Any]) -> InboundEvent | None:
        if cloud_event.get("type") != MESSAGE_CREATED:
            return None
        msg = (cloud_event.get("data") or {}).get("message") or {}
        if not msg:
            return None
        name = msg.get("name", "")
        space = (msg.get("space") or {}).get("name") or name.split("/messages/")[0]
        thread = (msg.get("thread") or {}).get("name", "")
        sender = msg.get("sender") or {}
        owner = await self.owner_ids()
        stype = await self.space_type(space)
        if space == self.twin.self_dm_target:
            conv = ConversationKind.SELF
        elif stype == "DIRECT_MESSAGE":
            conv = ConversationKind.DIRECT
        else:
            conv = ConversationKind.GROUP
        mentions = any(
            ((a.get("userMention") or {}).get("user") or {}).get("name") in owner
            for a in msg.get("annotations", [])
            if a.get("type") == "USER_MENTION"
        )
        sender_id = sender.get("name", "")
        return InboundEvent(
            event_id=str((cloud_event.get("attributes") or {}).get("id") or name),
            twin_id=self.twin.id,
            provider=self.ctx.instance,
            thread_id=thread_key(self.twin.id, "gchat", space, thread or name),
            conversation=conv,
            target=space,
            reply_ref=thread,
            # Chat payloads carry user ids, not emails; map the owner's id to their email so the
            # self-loop filter can compare against owner_email.
            sender_id=self.twin.owner_email if sender_id in owner else sender_id,
            sender_display=sender.get("displayName", ""),
            text=msg.get("argumentText") or msg.get("text", ""),
            mentions_owner=mentions or conv == ConversationKind.DIRECT,
            raw={"message_name": name, "space_type": stype},
        )

    async def _stream_one(self, spec: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        cmd = ["gws", "events", "+subscribe", "--poll-interval", str(self.settings.get("poll_interval", 5))]
        if sub := spec.get("subscription"):
            cmd += ["--subscription", sub]
        else:
            cmd += [
                "--target", spec["target"],
                "--event-types", ",".join(self.settings.get("event_types", [MESSAGE_CREATED])),
            ]
            if proj := self.settings.get("gcp_project"):
                cmd += ["--project", proj]
        backoff = 1.0
        while True:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env={**os.environ, **self.env}, limit=8 * 1024 * 1024,
            )
            audit("ingest.gchat.subscribed", twin_id=self.twin.id, spec=spec, pid=proc.pid)
            assert proc.stdout
            async for line in proc.stdout:
                backoff = 1.0
                line = line.strip()
                if not line.startswith(b"{"):
                    continue
                try:
                    yield json.loads(line)
                except json.JSONDecodeError:
                    log.warning("bad NDJSON line from gws: %r", line[:200])
            code = await proc.wait()
            audit("ingest.gchat.exited", twin_id=self.twin.id, code=code, retry_in=backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)

    async def _renew_loop(self) -> None:
        every = float(self.settings.get("renew_every_s", 1800))
        while True:
            await asyncio.sleep(every)
            try:
                await run_cmd(["gws", "events", "+renew", "--all", "--within", "2h"], env=self.env, timeout=120)
            except CommandError as e:
                log.warning("subscription renew failed: %s", e)

    async def events(self) -> AsyncIterator[InboundEvent]:
        specs = self.settings.get("subscriptions", [])
        if not specs:
            return
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        async def pump(spec):
            async for ev in self._stream_one(spec):
                await queue.put(ev)

        tasks = [asyncio.create_task(pump(s)) for s in specs]
        tasks.append(asyncio.create_task(self._renew_loop()))
        try:
            while True:
                ev = await self.to_event(await queue.get())
                if ev:
                    yield ev
        finally:
            for t in tasks:
                t.cancel()

    # ------------------------------------------------------------------ outbound
    async def send(self, msg: OutboundMessage) -> dict[str, Any]:
        params: dict[str, Any] = {"parent": msg.target}
        body: dict[str, Any] = {"text": msg.text}
        if msg.reply_ref:
            params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
            body["thread"] = {"name": msg.reply_ref}
        res = await self.gws("chat", "spaces", "messages", "create", params=params, body=body)
        return {"name": res.get("name") if isinstance(res, dict) else None}

    async def health(self) -> bool:
        try:
            await run_cmd(["gws", "auth", "status"], env=self.env, timeout=20)
            return True
        except CommandError:
            return False
