"""Project-scoped issue webhooks and replies for GitHub, GitLab and Jira Cloud."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from urllib.parse import quote

from devtwin.domain import ConversationKind, OutboundMessage
from devtwin.providers.rest import SignedChannel, request, secret


def plain(value):
    """Jira can supply either a string or an Atlassian Document Format tree."""
    if isinstance(value, str):
        return value
    if not isinstance(value, dict):
        return ""
    return value.get("text", "") + " ".join(plain(child) for child in value.get("content", []))


class IssueChannel(SignedChannel):
    def __init__(self, ctx, settings):
        super().__init__(ctx, settings)
        self.repo_name = settings.get("repo")
        if self.repo_name and not self.devtwin.repo(self.repo_name):
            raise ValueError("Unknown issue repository")
        if not self.repo_name and len(self.devtwin.repos) > 1:
            raise ValueError("Set repo on each issue channel for multi-repository profiles")

    def issue(self, body, sender, number, text):
        if not sender or str(sender) == str(self.settings["bot_id"]):
            return []
        if not re.fullmatch(r"(?:[A-Z][A-Z0-9_]*-)?[1-9][0-9]*", str(number)):
            raise ValueError("Invalid issue ID")
        delivery = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()
        return self.event(ConversationKind.WORK_ITEM, str(sender), text,
                          self.settings["project"], str(number), delivery)

    async def send(self, msg: OutboundMessage):
        if msg.target != self.settings["project"]:
            raise ValueError("Unexpected issue project")
        url, payload, auth = self.comment(quote(msg.reply_ref, safe=""), msg.text)
        result = await request("POST", url, json=payload, **auth)
        return {"id": result["id"]}


class GitHubIssues(IssueChannel):
    name = "github"

    def parse_webhook(self, headers, body):
        if body.get("repository", {}).get("full_name") != self.settings["project"]:
            return []
        issue = body.get("issue")
        if not issue or "pull_request" in issue:
            return []
        if body.get("action") in ("opened", "reopened", "assigned"):
            text = issue["title"] + "\n" + (issue.get("body") or "")
        elif body.get("action") == "created" and "comment" in body:
            text = body["comment"]["body"]
        else:
            return []
        return self.issue(body, body["sender"]["id"], issue["number"], text)

    def comment(self, ref, text):
        url = f"https://api.github.com/repos/{self.settings['project']}/issues/{ref}/comments"
        return url, {"body": text}, {"headers": {"Authorization": "Bearer " + secret(self.settings)}}


class GitLabIssues(IssueChannel):
    name = "gitlab"

    def verify(self, headers, raw):
        key = secret(self.settings, "webhook_secret_file")
        return hmac.compare_digest(key.encode(), headers.get("x-gitlab-token", "").encode())

    def parse_webhook(self, headers, body):
        if body.get("project", {}).get("path_with_namespace") != self.settings["project"]:
            return []
        attrs = body.get("object_attributes", {})
        if body.get("object_kind") == "issue" and attrs.get("action") in ("open", "reopen"):
            number = attrs["iid"]
            text = attrs["title"] + "\n" + (attrs.get("description") or "")
        elif body.get("object_kind") == "note" and attrs.get("noteable_type") == "Issue":
            if attrs.get("system") or attrs.get("action", "create") != "create":
                return []
            number, text = body["issue"]["iid"], attrs["note"]
        else:
            return []
        return self.issue(body, body["user"]["id"], number, text)

    def comment(self, ref, text):
        project = quote(self.settings["project"], safe="")
        url = f"https://gitlab.com/api/v4/projects/{project}/issues/{ref}/notes"
        return url, {"body": text}, {"headers": {"PRIVATE-TOKEN": secret(self.settings)}}


class JiraChannel(IssueChannel):
    name = "jira"
    signature_header = "x-hub-signature"

    def parse_webhook(self, headers, body):
        issue = body.get("issue", {})
        if not issue.get("key", "").startswith(self.settings["project"] + "-"):
            return []
        if body.get("webhookEvent") == "comment_created":
            comment = body["comment"]
            if comment.get("visibility"):
                return []  # never turn restricted comments into public replies
            actor, text = comment["author"], plain(comment["body"])
        elif body.get("webhookEvent") == "jira:issue_created":
            fields = issue["fields"]
            actor = body.get("user") or fields["reporter"]
            text = fields["summary"] + "\n" + plain(fields.get("description"))
        else:
            return []
        return self.issue(body, actor["accountId"], issue["key"], text)

    def comment(self, ref, text):
        site = self.settings["site"]
        if not re.fullmatch(r"[a-zA-Z0-9-]+", site):
            raise ValueError("Expected a Jira Cloud site name")
        url = f"https://{site}.atlassian.net/rest/api/3/issue/{ref}/comment"
        content = [{"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []}
                   for line in text.splitlines()]
        return url, {"body": {"type": "doc", "version": 1, "content": content}}, {
            "auth": (self.settings["email"], secret(self.settings))}
