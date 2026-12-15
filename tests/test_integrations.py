import hashlib
import hmac
import json
import time
from unittest.mock import AsyncMock

import httpx
import pytest

from devtwin import registry
from devtwin.app import create_app
from devtwin.config import DevTwinProfile, Settings, Topology
from devtwin.domain import ConversationKind, OutboundMessage
from devtwin.providers import chat, forges, issues
from devtwin.providers.base import ProviderContext


@pytest.fixture
def provider(tmp_path):
    token = tmp_path / "key"
    token.write_text("fixture\n")

    def make(name, kind="channels", **settings):
        profile = DevTwinProfile(id="a", owner_email="owner@example.com",
                                 command_channel=name, self_dm_target="private")
        ctx = ProviderContext(Settings(_env_file=None), profile, name)
        return registry.resolve(kind, name)(ctx, {
            "token_file": str(token), "webhook_secret_file": str(token), "team_id": "T",
            "bot_id": "42", "owner_id": "owner", "chat_ids": ["general"],
            "direct_chat_ids": ["private"], "email": "bot@example.com", "site": "test", **settings})
    return make


def signed(raw, timestamp):
    message = b"v0:" + timestamp.encode() + b":" + raw
    return {"x-slack-request-timestamp": timestamp,
            "x-slack-signature": "v0=" + hmac.digest(b"fixture", message, "sha256").hex()}


async def test_slack_http_challenge_and_replay(provider):
    slack = provider("slack")
    app = create_app(Settings(_env_file=None, azdo_webhook_secret="other"), Topology(), run_ingestion=False)
    from types import SimpleNamespace
    app.state.svc = SimpleNamespace(devtwin=lambda _: SimpleNamespace(channels={"slack": slack}))
    raw = json.dumps({"type": "url_verification", "challenge": "ok"}).encode()
    headers = signed(raw, str(int(time.time())))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/hooks/a/slack"
        result = await client.post(url, headers=headers, content=raw)
        assert result.json() == {"challenge": "ok"}
        assert (await client.post(url, headers=headers, content=raw+b" ")).status_code == 401
        assert (await client.post(url, headers=signed(raw, "1"), content=raw)).status_code == 401


async def test_slack_owner_and_thread(provider, monkeypatch):
    slack = provider("slack")
    event = {"type": "message", "channel_type": "im", "user": "owner", "channel": "private",
             "text": "approve a.test", "ts": "123"}
    data = {"event": event, "team_id": "T", "event_id": "evt"}
    [ev] = slack.parse_webhook({}, data)
    assert ev.sender_id == slack.devtwin.owner_email and ev.conversation == ConversationKind.SELF
    assert ev.text == "/approve a.test"
    event["user"] = "outsider"
    assert slack.parse_webhook({}, data) == []
    event.update(channel_type="channel", type="app_mention", channel="general", thread_ts="99")
    [ev] = slack.parse_webhook({}, data)
    send = AsyncMock(return_value={"ok": True, "ts": "456"})
    monkeypatch.setattr(chat, "request", send)
    await slack.send(OutboundMessage(provider="slack", target=ev.target, reply_ref=ev.reply_ref, text="hi"))
    assert send.await_args.kwargs["json"]["thread_ts"] == "99"
    event["bot_id"] = "B"
    assert slack.parse_webhook({}, data) == []


async def test_teams_poll_and_send(provider, monkeypatch):
    teams = provider("teams")
    msg = {"id": "1", "messageType": "message", "from": {"user": {"id": "owner"}},
           "body": {"contentType": "html", "content": "<p>reject a.test</p>"}}
    mock = AsyncMock(side_effect=[{"value": [msg], "@odata.nextLink": "https://graph.microsoft.com/page"},
                                 {"value": [dict(msg, **{"from": {"user": {"id": "42"}}})]}, {"id": "2"}])
    monkeypatch.setattr(chat, "request", mock)
    [ev] = [e async for e in teams.poll("private", "2026-01-01T00:00:00Z")]
    assert ev.text == "/reject a.test" and ev.conversation == ConversationKind.SELF
    assert await teams.notify_owner("done") == {"id": "2"}
    assert mock.await_args.args[1].endswith("/chats/private/messages")


@pytest.mark.parametrize(("name", "project", "payload", "expected"), [
    ("github", "org/repo", {"repository": {"full_name": "org/repo"}, "sender": {"id": 5},
                            "action": "created", "issue": {"number": 8}, "comment": {"body": "hi"}},
     "/repos/org/repo/issues/8/comments"),
    ("gitlab", "org/sub/repo", {"project": {"path_with_namespace": "org/sub/repo"}, "user": {"id": 5},
                                "object_kind": "issue", "object_attributes": {"action": "open", "iid": 7,
                                                                              "title": "hi"}},
     "/projects/org%2Fsub%2Frepo/issues/7/notes"),
    ("jira", "APP", {"webhookEvent": "comment_created", "issue": {"key": "APP-9"},
                     "comment": {"author": {"accountId": "5"}, "body": {"content": [{"text": "hi"}]}}},
     "/rest/api/3/issue/APP-9/comment"),
])
async def test_issue_roundtrip(provider, monkeypatch, name, project, payload, expected):
    channel = provider(name, project=project)
    raw = json.dumps(payload).encode()
    sig = "sha256=" + hmac.new(b"fixture", raw, hashlib.sha256).hexdigest()
    header = {"github": "x-hub-signature-256", "jira": "x-hub-signature", "gitlab": "x-gitlab-token"}[name]
    assert channel.verify({header: "fixture" if name == "gitlab" else sig}, raw)
    assert not channel.verify({}, raw)
    [ev] = channel.parse_webhook({}, payload)
    assert ev.text.strip() == "hi" and ev.conversation == ConversationKind.WORK_ITEM
    assert not provider(name, project="other").parse_webhook({}, payload)
    channel.settings["bot_id"] = "5"
    assert not channel.parse_webhook({}, payload)
    api = AsyncMock(return_value={"id": 9})
    monkeypatch.setattr(issues, "request", api)
    await channel.send(OutboundMessage(provider=name, target=ev.target, reply_ref=ev.reply_ref, text="done"))
    assert api.await_args.args[1].endswith(expected)
    assert "done" in str(api.await_args.kwargs["json"])


@pytest.mark.parametrize("name", ["github", "gitlab", "bitbucket"])
async def test_draft_publication(provider, name, monkeypatch, tmp_path):
    from devtwin.config import RepoSpec
    host = provider(name, "codehosts")
    repo = RepoSpec(name="app", url=f"https://{host.domain}/org/repo.git", base_ref="origin/release/1")
    peer = "devtwin/other"
    remote = {"github": [{"head": {"ref": peer, "repo": {"id": 1}}, "base": {"repo": {"id": 1}}}],
              "gitlab": [{"source_branch": peer, "source_project_id": 1, "target_project_id": 1}],
              "bitbucket": {"values": [{"source": {"branch": {"name": peer}, "repository": {"uuid": "1"}},
                                        "destination": {"branch": {"name": "release/1"},
                                                        "repository": {"uuid": "1"}}}]}}
    api = AsyncMock(side_effect=[remote[name], {"id": 7, "iid": 7, "number": 7, "html_url": "url",
                                               "web_url": "url", "links": {"html": {"href": "url"}}}])
    check, push = AsyncMock(return_value="checked"), AsyncMock()
    monkeypatch.setattr(forges, "request", api)
    monkeypatch.setattr(forges, "check_proposal", check)
    monkeypatch.setattr(forges, "run_cmd", push)
    result = await host.create_draft_pr(repo, tmp_path, "devtwin/test", "fix", "body")
    assert result == {"id": 7, "url": "url"}
    assert check.await_args.args[2:4] == ("release/1", [peer])
    assert push.await_args.args[0][-1] == "checked:refs/heads/devtwin/test"
    payload = api.await_args.kwargs["json"]
    assert payload.get("draft") is True or payload["title"] == "Draft: fix"
    assert "release/1" in str(payload)
    repo.url = "https://other.example/org/repo"
    with pytest.raises(ValueError):
        await host.create_draft_pr(repo, tmp_path, "devtwin/test", "fix", "body")


async def test_http_webhooks_fail_closed_and_readyz_is_cached(monkeypatch):
    import base64
    from types import SimpleNamespace

    from devtwin.app import _basic_ok
    from devtwin.providers.azdo import AzureDevOpsChannel
    from devtwin.providers.local import LocalChannel
    from devtwin.runtime.telemetry import AuditTelemetryProvider

    assert _basic_ok("Basic " + base64.b64encode(b":pw").decode(), "") is False
    assert _basic_ok("Basic " + base64.b64encode(b":pw").decode(), "pw") is True

    monkeypatch.setenv("DEVTWIN_ADMIN_TOKEN", "adm-secret")
    profile = DevTwinProfile(id="alice", owner_email="alice@example.com", command_channel="local")
    pctx = ProviderContext(Settings(_env_file=None), profile, "azdo")
    azdo = AzureDevOpsChannel(pctx, {"organization": "https://dev.azure.com/o", "project": "p"})
    local = LocalChannel(ProviderContext(Settings(_env_file=None), profile, "local"), {})

    health_calls = 0

    async def fake_health() -> bool:
        nonlocal health_calls
        health_calls += 1
        return True

    local.health = fake_health  # type: ignore[method-assign]
    azdo.health = fake_health  # type: ignore[method-assign]

    tel = AuditTelemetryProvider()
    tel.inc("devtwin_events_ingested_total", devtwin_id="alice")

    app = create_app(Settings(_env_file=None, azdo_webhook_secret=""), Topology(), run_ingestion=False)
    tc = SimpleNamespace(channels={"azdo": azdo, "local": local}, codehosts={})
    app.state.svc = SimpleNamespace(devtwin=lambda tid: tc, devtwins={"alice": tc}, telemetry=tel)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # Unconfigured AzDO webhook secret fails closed (401)
        r = await client.post("/hooks/alice/azdo", json={"eventType": "workitem.updated"})
        assert r.status_code == 401

        # Non-webhook channel fails closed (401)
        r_local = await client.post("/hooks/alice/local", json={"text": "hi"})
        assert r_local.status_code == 401

        # /readyz returns minimal body (no devtwin IDs) and caches result
        r1 = await client.get("/readyz")
        r2 = await client.get("/readyz")
        assert r1.status_code == 200 and r1.json() == {"status": "ready"}
        assert r2.status_code == 200 and r2.json() == {"status": "ready"}
        assert "alice" not in r1.text
        assert health_calls == 2  # once for local + once for azdo, NOT re-probed on r2

        # Unhealthy cache -> 503 with minimal body
        app.state.health_cache = {"ok": False, "devtwins": {"alice": {"channel:azdo": False}}, "checked_at": "t"}
        r_bad = await client.get("/readyz")
        assert r_bad.status_code == 503
        assert "alice" not in r_bad.text

        # /admin/health requires admin token and exposes full diagnostics
        assert (await client.get("/admin/health")).status_code == 401
        r_adm = await client.get("/admin/health", headers={"Authorization": "Bearer adm-secret"})
        assert r_adm.status_code == 200
        assert r_adm.json()["devtwins"]["alice"]["channel:azdo"] is False

        # /admin/metrics requires admin token and serves Prometheus text
        assert (await client.get("/admin/metrics")).status_code == 401
        r_met = await client.get("/admin/metrics", headers={"Authorization": "Bearer adm-secret"})
        assert r_met.status_code == 200
        assert 'devtwin_events_ingested_total{devtwin_id="alice"} 1' in r_met.text
