from __future__ import annotations

from twin.config import Settings, TwinProfile
from twin.domain import ConversationKind
from twin.providers.azdo import AzureDevOpsChannel
from twin.providers.base import ProviderContext
from twin.providers.gchat import GoogleChatChannel

P = TwinProfile(id="alice", owner_email="alice@corp.com", self_dm_target="spaces/SELF")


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
