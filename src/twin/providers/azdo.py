"""Azure DevOps: a webhook-driven channel (work-item / PR comments) and a code host (draft PRs).

Settings (shared by both classes):
  organization:   https://dev.azure.com/<org>
  project:        default project
  pat_file:       file with a PAT (optional; otherwise the ambient ``az login`` identity is used)
  owner_aliases:  extra strings that count as a mention of the owner (display name, alias)
  mcp_domains:    domains exposed read-only to the worker (default core work work-items repositories search)
  mcp_version:    @azure-devops/mcp version (default pinned)
"""

from __future__ import annotations

import base64
import json
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from twin.config import RepoSpec
from twin.domain import (
    ActionKind,
    ConversationKind,
    InboundEvent,
    OutboundMessage,
    ProposedAction,
    thread_key,
)
from twin.providers.base import ChannelProvider, CodeHostProvider, run_cmd

ADO_RESOURCE = "499b84ac-1321-427f-aa17-267ca6975798"  # Azure DevOps AAD resource id
MCP_VERSION = "2.11.0"
_TAG = re.compile(r"<[^>]+>")


class _AzdoMixin:
    settings: dict[str, Any]

    @property
    def org(self) -> str:
        return self.settings["organization"].rstrip("/")

    @property
    def project(self) -> str:
        return self.settings.get("project", "")

    def _pat(self) -> str | None:
        if f := self.settings.get("pat_file"):
            return Path(f).expanduser().read_text().strip()
        return None

    @property
    def env(self) -> dict[str, str]:
        pat = self._pat()
        return {"AZURE_DEVOPS_EXT_PAT": pat} if pat else {}

    async def az(self, *args: str, timeout: float = 90) -> Any:
        out = await run_cmd(["az", *args, "--org", self.org, "-o", "json"], env=self.env, timeout=timeout)
        return json.loads(out) if out.strip() else {}

    async def invoke(self, area: str, resource: str, route: dict[str, Any], body: dict | None,
                     method: str = "POST") -> Any:
        route_args = [f"{k}={v}" for k, v in route.items()]
        cmd = ["devops", "invoke", "--area", area, "--resource", resource, "--http-method", method,
               "--api-version", "7.1", "--route-parameters", *route_args]
        if body is None:
            return await self.az(*cmd)
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=True) as fh:
            json.dump(body, fh)
            fh.flush()
            return await self.az(*cmd, "--in-file", fh.name)

    async def git_auth_env(self) -> dict[str, str]:
        """Auth header for git, passed via GIT_CONFIG_* env so it never appears in argv or .git/config."""
        if pat := self._pat():
            header = "Authorization: Basic " + base64.b64encode(f":{pat}".encode()).decode()
        else:
            tok = json.loads(await run_cmd(
                ["az", "account", "get-access-token", "--resource", ADO_RESOURCE, "-o", "json"], timeout=30
            ))["accessToken"]
            header = f"Authorization: Bearer {tok}"
        return {"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "http.extraHeader", "GIT_CONFIG_VALUE_0": header}


def _email(identity: Any) -> str:
    if isinstance(identity, dict):
        return (identity.get("uniqueName") or identity.get("mailAddress") or "").lower()
    if isinstance(identity, str):  # "Display Name <email>"
        m = re.search(r"<([^>]+)>", identity)
        return (m.group(1) if m else identity).lower()
    return ""


class AzureDevOpsChannel(_AzdoMixin, ChannelProvider):
    name = "azdo"

    def _mentions(self, text: str, *identities: Any) -> bool:
        owner = self.twin.owner_email.lower()
        if any(_email(i) == owner for i in identities):
            return True
        aliases = [owner, *[a.lower() for a in self.settings.get("owner_aliases", [])]]
        low = text.lower()
        return any(a and a in low for a in aliases)

    def parse_webhook(self, headers: Mapping[str, str], body: dict[str, Any]) -> list[InboundEvent]:
        et = body.get("eventType", "")
        res = body.get("resource") or {}
        common = {"event_id": str(body.get("id") or body.get("notificationId") or ""),
                  "twin_id": self.twin.id, "provider": self.ctx.instance}
        project = ((body.get("resourceContainers") or {}).get("project") or {}).get("id", self.project)

        if et in ("workitem.updated", "workitem.commented", "workitem.created"):
            wid = res.get("workItemId") or res.get("id")
            fields = (res.get("revision") or {}).get("fields") or res.get("fields") or {}
            changed = res.get("fields") or {}
            history = fields.get("System.History") or (changed.get("System.History") or {}).get("newValue", "")
            text = _TAG.sub("", history or fields.get("System.Title", "")).strip()
            sender = res.get("revisedBy") or fields.get("System.ChangedBy")
            assigned = fields.get("System.AssignedTo")
            return [InboundEvent(
                **common, thread_id=thread_key(self.twin.id, "azdo", "wi", str(wid)),
                conversation=ConversationKind.WORK_ITEM, target=f"{project}/{wid}", reply_ref=str(wid),
                sender_id=_email(sender), sender_display=str(sender),
                text=f"[{et}] {fields.get('System.Title', '')}\n{text}".strip(),
                mentions_owner=self._mentions(text, assigned),
                raw={"event_type": et, "work_item_id": wid, "project": project},
            )]

        if et in ("git.pullrequest.created", "ms.vss-code.git-pullrequest-comment-event"):
            pr = res.get("pullRequest") or res
            repo_id = (pr.get("repository") or {}).get("id", "")
            pr_id = str(pr.get("pullRequestId", ""))
            if et == "git.pullrequest.created":
                sender, text, reply = pr.get("createdBy"), f"{pr.get('title', '')}\n{pr.get('description', '')}", ""
            else:
                c = res.get("comment") or {}
                sender, text = c.get("author"), c.get("content", "")
                href = ((c.get("_links") or {}).get("threads") or {}).get("href", "")
                reply = href.rstrip("/").rsplit("/", 1)[-1] if href else ""
            reviewers = [r for r in pr.get("reviewers", [])]
            return [InboundEvent(
                **common, thread_id=thread_key(self.twin.id, "azdo", "pr", repo_id, pr_id),
                conversation=ConversationKind.PULL_REQUEST, target=f"{project}/{repo_id}/{pr_id}",
                reply_ref=reply, sender_id=_email(sender), sender_display=str((sender or {}).get("displayName", "")),
                text=f"[{et}] {text}".strip(), mentions_owner=self._mentions(text, *reviewers),
                raw={"event_type": et, "repo_id": repo_id, "pr_id": pr_id, "project": project},
            )]
        return []

    async def send(self, msg: OutboundMessage) -> dict[str, Any]:
        parts = msg.target.split("/")
        if len(parts) == 2:  # work item comment
            project, wid = parts
            res = await self.invoke("wit", "comments", {"project": project, "workItemId": wid},
                                    {"text": msg.text}, method="POST")
            return {"comment_id": res.get("id")}
        project, repo_id, pr_id = parts
        route = {"project": project, "repositoryId": repo_id, "pullRequestId": pr_id}
        if msg.reply_ref:
            res = await self.invoke("git", "pullRequestThreadComments", {**route, "threadId": msg.reply_ref},
                                    {"content": msg.text, "commentType": 1})
        else:
            res = await self.invoke("git", "pullRequestThreads", route,
                                    {"comments": [{"content": msg.text, "commentType": 1}], "status": 1})
        return {"id": res.get("id")}

    async def notify_owner(self, text: str) -> dict[str, Any]:
        raise NotImplementedError("Azure DevOps has no private owner channel; use a chat command_channel")

    async def health(self) -> bool:
        try:
            await self.az("devops", "project", "list", "--top", "1", timeout=30)
            return True
        except Exception:
            return False


class AzureDevOpsCodeHost(_AzdoMixin, CodeHostProvider):
    name = "azdo"

    def _repo_name(self, repo: RepoSpec) -> str:
        return repo.url.rstrip("/").rsplit("/_git/", 1)[-1] if "/_git/" in repo.url else repo.name

    async def create_draft_pr(self, repo: RepoSpec, worktree: Path, branch: str, title: str,
                              body: str) -> dict[str, Any]:
        env = await self.git_auth_env()
        await run_cmd(["git", "push", repo.url, f"HEAD:refs/heads/{branch}"], cwd=worktree, env=env, timeout=180)
        target = repo.base_ref.split("/", 1)[-1]
        pr = await self.az(
            "repos", "pr", "create", "--draft", "true", "--repository", self._repo_name(repo),
            "--project", self.settings.get("project", ""), "--source-branch", branch,
            "--target-branch", target, "--title", title[:400], "--description", body[:4000],
        )
        pid = pr.get("pullRequestId")
        url = f"{self.org}/{self.project}/_git/{self._repo_name(repo)}/pullrequest/{pid}"
        return {"url": url, "id": pid}

    async def apply_action(self, action: ProposedAction) -> dict[str, Any]:
        if action.kind != ActionKind.UPDATE_WORK_ITEM:
            raise ValueError(f"azdo cannot apply {action.kind}")
        p = action.params
        args = ["boards", "work-item", "update", "--id", str(p["id"])]
        if s := p.get("state"):
            args += ["--state", s]
        if action.body:
            args += ["--discussion", action.body]
        if fields := p.get("fields"):
            args += ["--fields", *[f"{k}={v}" for k, v in fields.items()]]
        res = await self.az(*args)
        return {"id": res.get("id"), "rev": res.get("rev")}

    def mcp_servers(self) -> dict[str, Any]:
        org_name = self.org.rsplit("/", 1)[-1]
        domains = self.settings.get("mcp_domains", ["core", "work", "work-items", "repositories", "search"])
        auth = "pat" if self._pat() else "azcli"
        return {"ado": {
            "type": "stdio", "command": "npx",
            "args": ["-y", f"@azure-devops/mcp@{self.settings.get('mcp_version', MCP_VERSION)}", org_name,
                     "--authentication", auth, "-d", *domains],
        }}

    def worker_env(self) -> dict[str, str]:
        pat = self._pat()
        return {"PERSONAL_ACCESS_TOKEN": base64.b64encode(f":{pat}".encode()).decode()} if pat else {}
