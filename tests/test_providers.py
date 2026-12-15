from __future__ import annotations

from devtwin.config import DevTwinProfile, Settings
from devtwin.domain import ConversationKind
from devtwin.providers.azdo import AzureDevOpsChannel
from devtwin.providers.base import ProviderContext
from devtwin.providers.gchat import GoogleChatChannel

P = DevTwinProfile(id="alice", owner_email="alice@corp.com", self_dm_target="spaces/SELF")


def ctx(name):
    return ProviderContext(Settings(_env_file=None), P, name)


async def test_gchat_cloud_event_parsing():
    ch = GoogleChatChannel(ctx("gchat"), {"owner_user_ids": ["users/111"]})
    ch._space_cache = {"spaces/G": "SPACE", "spaces/D": "DIRECT_MESSAGE", "spaces/SELF": "DIRECT_MESSAGE"}
    ev = {"type": "google.workspace.chat.message.v1.created", "attributes": {"id": "ce-1"},
          "data": {"message": {"name": "spaces/G/messages/M1", "space": {"name": "spaces/G"},
                               "thread": {"name": "spaces/G/threads/T1"}, "text": "@Alice is the API down?",
                               "argumentText": "is the API down?",
                               "sender": {"name": "users/222", "displayName": "Bob"},
                               "annotations": [{"type": "USER_MENTION", "userMention": {"user": {"name": "users/111"}}}]}}}
    e = await ch.to_event(ev)
    assert e.conversation == ConversationKind.GROUP and e.mentions_owner and e.text == "is the API down?"
    assert e.reply_ref == "spaces/G/threads/T1" and e.event_id == "ce-1" and e.thread_id.startswith("alice.gchat_")

    own = {**ev, "data": {"message": {**ev["data"]["message"], "sender": {"name": "users/111"},
                                      "space": {"name": "spaces/SELF"}}}}
    e2 = await ch.to_event(own)
    assert e2.conversation == ConversationKind.SELF and e2.sender_id == "alice@corp.com"
    assert await ch.to_event({"type": "google.workspace.chat.reaction.v1.created"}) is None


def test_azdo_webhooks():
    ch = AzureDevOpsChannel(ctx("azdo"), {"organization": "https://dev.azure.com/o", "project": "p"})
    wi = {"id": "n1", "eventType": "workitem.updated", "resourceContainers": {"project": {"id": "P1"}},
          "resource": {"workItemId": 42, "revisedBy": {"uniqueName": "bob@corp.com"},
                       "revision": {"fields": {"System.Title": "Login fails", "System.History": "<div>please look</div>",
                                               "System.AssignedTo": {"uniqueName": "alice@corp.com"}}}}}
    [e] = ch.parse_webhook({}, wi)
    assert e.thread_id == "alice.azdo_wi_42" and e.mentions_owner and "please look" in e.text
    assert e.target == "P1/42" and e.sender_id == "bob@corp.com"

    pr = {"id": "n2", "eventType": "ms.vss-code.git-pullrequest-comment-event",
          "resourceContainers": {"project": {"id": "P1"}},
          "resource": {"comment": {"content": "alice@corp.com can you review?", "author": {"uniqueName": "bob@corp.com"},
                                   "_links": {"threads": {"href": "https://x/threads/9"}}},
                       "pullRequest": {"pullRequestId": 7, "repository": {"id": "R1"}}}}
    [e] = ch.parse_webhook({}, pr)
    assert e.thread_id == "alice.azdo_pr_R1_7" and e.reply_ref == "9" and e.mentions_owner
    assert ch.parse_webhook({}, {"eventType": "build.complete"}) == []


def test_azdo_pat_scoped_to_mcp_server_not_worker_env(tmp_path):
    from devtwin.providers.azdo import AzureDevOpsCodeHost

    pat = tmp_path / "pat"
    pat.write_text("secret-pat")
    host = AzureDevOpsCodeHost(ctx("azdo"), {"organization": "https://dev.azure.com/o", "pat_file": str(pat)})
    srv = host.mcp_servers()["ado"]
    assert srv["env"]["PERSONAL_ACCESS_TOKEN"] and "--authentication" in srv["args"] and "pat" in srv["args"]
    assert not hasattr(host, "worker_env")


def test_azdo_work_item_event_shape():
    ch = AzureDevOpsChannel(ctx("azdo"), {"organization": "https://dev.azure.com/o", "project": "p"})
    e = ch.work_item_event({"id": 7, "rev": 1, "fields": {
        "System.WorkItemType": "Task", "System.Title": "Enhance responsiveness", "System.TeamProject": "p",
        "System.Description": "<div>Make <b>challenges</b> page mobile friendly</div>",
        "System.CreatedBy": {"uniqueName": "Bob@corp.com", "displayName": "Bob"}}}, reason="assigned")
    assert e.thread_id == "alice.azdo_wi_7" and e.conversation == ConversationKind.WORK_ITEM
    assert e.target == "p/7" and e.reply_ref == "7" and "challenges" in e.text and "<b>" not in e.text
    assert e.sender_id == "bob@corp.com" and e.raw["url"].endswith("/p/_workitems/edit/7")


def test_webhook_verification_fails_closed_by_default(tmp_path):
    import base64

    from devtwin.providers.azdo import _wiql_quote
    from devtwin.providers.local import LocalChannel

    # Non-webhook channels fail closed by default
    local = LocalChannel(ctx("local"), {})
    assert local.verify_webhook({}, b"{}") is False
    gchat = GoogleChatChannel(ctx("gchat"), {})
    assert gchat.verify_webhook({}, b"{}") is False

    # AzDO fails closed when no secret configured
    azdo = AzureDevOpsChannel(ctx("azdo"), {"organization": "https://dev.azure.com/o", "project": "O'Brien"})
    auth = "Basic " + base64.b64encode(b"user:s3cr3t").decode()
    assert azdo.verify_webhook({"Authorization": auth}, b"{}", fallback_secret="") is False
    # Accepts fallback secret
    assert azdo.verify_webhook({"Authorization": auth}, b"{}", fallback_secret="s3cr3t") is True
    assert azdo.verify_webhook({"Authorization": auth}, b"{}", fallback_secret="wrong") is False

    # Per-channel webhook_secret_file overrides fallback
    sec_file = tmp_path / "azdo_secret"
    sec_file.write_text("file-secret\n")
    azdo_file = AzureDevOpsChannel(
        ctx("azdo"),
        {"organization": "https://dev.azure.com/o", "project": "p", "webhook_secret_file": str(sec_file)},
    )
    file_auth = "Basic " + base64.b64encode(b":file-secret").decode()
    assert azdo_file.verify_webhook({"authorization": file_auth}, b"{}", fallback_secret="s3cr3t") is True
    assert azdo_file.verify_webhook({"authorization": auth}, b"{}", fallback_secret="s3cr3t") is False

    # WIQL single quote escaping
    assert _wiql_quote("O'Brien") == "'O''Brien'"


async def test_rest_request_retries_on_429_5xx_and_transport_error(monkeypatch):
    import httpx
    import pytest

    from devtwin.providers import rest

    attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "0"}, request=req)
        if attempts == 2:
            raise httpx.ConnectError("transient", request=req)
        if attempts == 3:
            return httpx.Response(503, request=req)
        return httpx.Response(200, json={"ok": True}, request=req)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(rest, "get_client", lambda: client)

    try:
        data = await rest.request("GET", "https://example.test/api", retries=3, base_delay=0.0)
        assert data == {"ok": True}
        assert attempts == 4

        # Exhausting retries raises
        attempts = 0

        def always_500(req: httpx.Request) -> httpx.Response:
            return httpx.Response(500, request=req)

        fail_client = httpx.AsyncClient(transport=httpx.MockTransport(always_500))
        monkeypatch.setattr(rest, "get_client", lambda: fail_client)
        try:
            with pytest.raises(httpx.HTTPStatusError):
                await rest.request("GET", "https://example.test/fail", retries=1, base_delay=0.0)
        finally:
            await fail_client.aclose()
    finally:
        await client.aclose()


async def test_channel_cursor_persistence():
    from devtwin.runtime.ledger import MemoryLedger

    ch = GoogleChatChannel(ctx("gchat"), {"owner_user_ids": ["users/1"]})
    # Safe no-op without ledger
    assert await ch._load_cursor("spaces/A") is None
    await ch._save_cursor("spaces/A", "2026-01-01T00:00:00Z")

    led = MemoryLedger()
    ch.attach_ledger(led)
    await ch._save_cursor("spaces/A", "2026-01-01T00:00:00Z")
    assert await ch._load_cursor("spaces/A") == "2026-01-01T00:00:00Z"
